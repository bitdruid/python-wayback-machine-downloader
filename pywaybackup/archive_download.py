import gzip
import http.client
import os
import re
import threading
import time
import urllib.parse
from gzip import BadGzipFile
from http import HTTPStatus
from importlib.metadata import version
from socket import timeout
from urllib.parse import urljoin

from pywaybackup.Exception import Exception as ex
from pywaybackup.helper import add_html_extension, check_nt, move_index, url_get_timestamp
from pywaybackup.SnapshotCollection import SnapshotCollection
from pywaybackup.Verbosity import Verbosity as vb
from pywaybackup.Worker import Worker


class DownloadContext:
    """
    Context object for managing the state of a single snapshot download.

    Attributes:
        snapshot_url (str): The URL of the snapshot to download.
        headers (dict): HTTP headers for the request.
        encoded_download_url (str): URL-encoded request target (path + query) of the snapshot.
        output_file (str): Path to the output file for the download.
        output_path (str): Directory path for waybackup output.
        response: HTTP response object.
        response_data: Raw response data.
        response_status (int): HTTP status code of the response.
    """

    def __init__(self, snapshot_url: str):
        """
        Initialize the download context for a snapshot URL.

        Args:
            snapshot_url (str): The URL of the snapshot to download.
        """
        self.snapshot_url = snapshot_url
        self.headers = {"User-Agent": f"bitdruid-python-wayback-downloader/{version('pywaybackup')}"}
        self.encoded_download_url = self.encode_url(snapshot_url)
        self.output_file = None
        self.output_path = None
        self.response = None
        self.response_data = None
        self.response_status = None

    def encode_url(self, url: str) -> str:
        """
        Build the encoded request target (path + query) for a snapshot URL.

        Only the path is returned: web.archive.org answers absolute-form request
        targets ("GET https://...") with 429 (#63). URL delimiters such as "?", "&"
        and "=" and existing percent-escapes are kept, otherwise queries end up
        in the path and return 404 (#64). The fragment is dropped, as it is never
        sent to the server.

        Args:
            url (str): The URL to encode.
        Returns:
            str: The encoded request target.
        """
        parts = urllib.parse.urlsplit(url)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        target = urllib.parse.quote(target, safe=":/?@!$&'()*+,;=%[]")
        # escape a "%" that does not start a valid percent-escape
        return re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", target)

    @property
    def response_status_message(self):
        """
        str: Human-readable HTTP status message for the response status code.
        """
        return HTTPStatus(self.response_status).phrase if self.response_status else "No Status"


class DownloadArchive:
    """
    Manages the download process for a collection of snapshots using multiple workers.

    Attributes:
        mode (str): Download mode ('first', 'last', or default).
        output (str): Directory path for waybackup output.
        retry (int): Number of retry attempts per snapshot.
        no_redirect (bool): If True, disables redirect handling.
        delay (int): Delay in seconds between downloads.
        workers (int): Number of worker threads to use.
        sc (SnapshotCollection): The snapshot collection being processed.
    """

    _write_lock = threading.Lock()

    def __init__(
        self,
        mode: str,
        output: str,
        retry: int,
        no_redirect: bool,
        delay: int,
        wait: int,
        workers: int,
        merge_www: bool = True,
        job_id=None,
    ):
        """
        Initialize the download manager with configuration options.

        Args:
            mode (str): Download mode.
            output (str): Output directory.
            retry (int): Number of retry attempts.
            no_redirect (bool): Disable redirect handling if True.
            delay (int): Delay between downloads in seconds.
            workers (int): Number of worker threads.
            merge_www (bool): Write www and non-www snapshots into the same folder.
            job_id (int, optional): Job the workers claim snapshots from.
        """
        self.mode = mode
        self.output = output
        self.merge_www = merge_www
        self.job_id = job_id
        self.retry = retry
        self.no_redirect = no_redirect
        self.delay = delay
        self.wait = wait
        self.workers = workers
        self.sc = None

    def run(self, SnapshotCollection: SnapshotCollection):
        """
        Start the download process for the given snapshot collection.

        Args:
            SnapshotCollection (SnapshotCollection): The collection of snapshots to download.
        """
        self.sc = SnapshotCollection
        if self.sc._snapshot_unhandled == 0:
            vb.write(content="\nNothing to download")
            return
        self._spawn_workers()

    def _spawn_workers(self):
        """
        Spawn and start worker threads for downloading snapshots.
        """
        vb.write(
            content="\nDownloading snapshots...",
        )
        vb.progress(progress=0, maxval=self.sc._snapshot_total)
        vb.progress(progress=self.sc._filter_skip)

        threads = []
        for i in range(self.workers):
            worker = Worker(id=i + 1, output=self.output, mode=self.mode, merge_www=self.merge_www, job_id=self.job_id)
            vb.write(verbose=True, content=f"\n-----> Starting Worker: {worker.id}")
            thread = threading.Thread(target=self._download_loop, args=(worker,), daemon=True)
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

    def _download_loop(self, worker: Worker):
        """
        Main loop for a worker thread to process and download snapshots.

        Args:
            worker (Worker): The worker instance handling downloads.
        """
        try:
            worker.init()

            while True:
                worker.assign_snapshot(total_amount=self.sc._snapshot_total)
                if not worker.snapshot:
                    break

                retry_max_attempt = max(self.retry, 1)

                while worker.attempt <= retry_max_attempt:  # retry as given by user
                    worker.message.store(
                        verbose=True,
                        content=(
                            f"\n-----> Worker: {worker.id}"
                            f" - Attempt: [{worker.attempt}/{retry_max_attempt}]"
                            f" Snapshot ID: [{worker.snapshot.counter}/{self.sc._snapshot_total}]"
                        ),
                    )
                    download_attempt = 1
                    download_max_attempt = 3

                    while download_attempt <= download_max_attempt:  # reconnect as given by system
                        download_status = False

                        try:
                            download_status = self._download(worker=worker)

                        except (
                            timeout,
                            ConnectionRefusedError,
                            ConnectionResetError,
                            http.client.HTTPException,
                            Exception,
                        ) as e:
                            if isinstance(e, (timeout, ConnectionRefusedError, ConnectionResetError)):
                                if download_attempt < download_max_attempt:
                                    download_attempt += 1  # try again 2x with same connection
                                    vb.write(
                                        verbose=True,
                                        content=(
                                            f"\n-----> Worker: {worker.id}"
                                            f" - Attempt: [{worker.attempt}/{retry_max_attempt}]"
                                            f" Snapshot ID: [{worker.snapshot.counter}/{self.sc._snapshot_total}]"
                                            f" - {e.__class__.__name__} - requesting again in 50 seconds..."
                                        ),
                                    )
                                    vb.write(
                                        verbose=False,
                                        content=(
                                            f"Worker: {worker.id}"
                                            f" - Snapshot {worker.snapshot.counter}/{self.sc._snapshot_total}"
                                            f" - requesting again in 50 seconds..."
                                        ),
                                    )
                                    time.sleep(50)
                                    continue

                            elif isinstance(e, http.client.HTTPException):
                                if download_attempt < download_max_attempt:
                                    download_attempt = download_max_attempt  # try again 1x with new connection
                                    vb.write(
                                        verbose=True,
                                        content=(
                                            f"\n-----> Worker: {worker.id}"
                                            f" - Attempt: [{worker.attempt}/{retry_max_attempt}]"
                                            f" Snapshot ID: [{worker.snapshot.counter}/{self.sc._snapshot_total}]"
                                            f" - {e.__class__.__name__} - renewing connection in {self.wait * download_attempt} seconds..."
                                        ),
                                    )
                                    vb.write(
                                        verbose=False,
                                        content=(
                                            f"Worker: {worker.id}"
                                            f" - Snapshot {worker.snapshot.counter}/{self.sc._snapshot_total}"
                                            f" - renewing connection in {self.wait * download_attempt} seconds..."
                                        ),
                                    )
                                    time.sleep(self.wait * download_attempt)
                                    worker.refresh_connection()
                                    continue
                            else:
                                ex.exception(
                                    message=(
                                        f"\n-----> Worker: {worker.id}"
                                        f" - Attempt: [{worker.attempt}/{retry_max_attempt}]"
                                        f" Snapshot ID: [{worker.snapshot.counter}/{self.sc._snapshot_total}]"
                                        f" - EXCEPTION - {e}"
                                    ),
                                    e=e,
                                )
                                worker.attempt = retry_max_attempt
                                break

                        if download_status:
                            worker.message.write()
                            worker.attempt = retry_max_attempt
                            self.sc._snapshot_handled += 1
                            vb.progress(1)
                            break  # break all loops because of successful download

                        # depends on user - retries after timeout or proceed to next snapshot
                        if self.retry > 0:
                            worker.message.store(
                                verbose=True,
                                result="FAILED",
                                content=f"retry timeout: {self.wait * worker.attempt} seconds...",
                            )
                            worker.message.write()
                            time.sleep(self.wait * worker.attempt)
                        else:
                            worker.message.store(verbose=None, result="FAILED", content="no attempt left")
                            worker.message.write()
                        self.sc._snapshot_handled += 1
                        break  # break all loops and do a user-defined retry

                    worker.attempt += 1

                if self.delay > 0:
                    vb.write(verbose=True, content=f"\n-----> Worker: {worker.id} - Delay: {self.delay} seconds")
                    time.sleep(self.delay)

        except Exception as e:
            ex.exception(f"\nWorker: {worker.id} - Exception", e)
        finally:
            worker.close()

    def _download(self, worker: Worker):
        """
        Download a single snapshot using the provided worker.

        Args:
            worker (Worker): The worker instance handling the download.
        Returns:
            bool: True if download was successful, False otherwise.
        """
        context = DownloadContext(snapshot_url=worker.snapshot.url_archive)

        self.__download_response(context=context, worker=worker)
        worker.snapshot.response_status = context.response_status

        if not self.no_redirect and context.response_status == 302:
            self.__handle_redirect(context=context, worker=worker)

        if context.response_status == 200:
            context.output_file = worker.snapshot.create_output()
            context.output_file = add_html_extension(context.output_file, context.response_data)
            context.output_path = os.path.dirname(context.output_file)

            # if output_file is too long for windows, skip download
            try:
                self.__dl_nt_path_too_long(context, worker)
            except Exception:
                return False

            # create path or move file if path exists as file or file exists as directory
            self.__dl_move_path_or_file(context)

            # check, write and record the file under one lock because two snapshots can
            # target the same file and the decision depends on which one is recorded
            with self._write_lock:
                # download file if not existing, or replace a worse snapshot of this job (#62)
                if not os.path.isfile(context.output_file) or self.__dl_supersedes(context, worker):
                    with open(context.output_file, "wb") as file:
                        file.write(context.response_data)

                    # check if file is downloaded
                    if os.path.isfile(context.output_file):
                        return self.__dl_result(context, worker, "SUCCESS")
                else:
                    return self.__dl_result(context, worker, "EXISTING")
        else:
            return self.__dl_fail(context, worker)

    def __dl_supersedes(self, context: DownloadContext, worker: Worker) -> bool:
        """
        Check if the snapshot should replace the existing file written by another snapshot of this job.

        `/page` and `/page.html` pass the mode filter as different urls, but once
        `/page` is sniffed as html both write `page.html`. Without this, the
        snapshot processed first would win instead of the newest (last) or the
        oldest (first) one.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
        Returns:
            bool: True if the existing file has to be overwritten.
        """
        if self.mode not in ("last", "first"):
            return False  # mode all writes into timestamp folders
        existing = worker.snapshot.written_by(context.output_file)
        if existing is None:
            return False  # from an earlier run or another job: keep as before
        if self.mode == "last":
            return worker.snapshot.timestamp > existing
        return worker.snapshot.timestamp < existing

    def __handle_redirect(self, context: DownloadContext, worker: Worker) -> None:
        """
        Handle HTTP redirects for a snapshot download.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
        """
        worker.message.store(
            verbose=True, result="REDIRECT", content=f"{context.response_status} {context.response_status_message}"
        )
        worker.message.store(verbose=True, result="", info="FROM", content=context.snapshot_url)
        for _ in range(5):
            self.__download_response(context=context, worker=worker)
            location = context.response.getheader("Location")
            if location:
                resolved_location = urljoin(context.snapshot_url, location)
                context.encoded_download_url = context.encode_url(resolved_location)
                worker.message.store(verbose=True, result="", info="TO", content=location)
                worker.snapshot.redirect_timestamp = url_get_timestamp(resolved_location)
                worker.snapshot.redirect_url = context.snapshot_url
            else:
                break

    def __dl_nt_path_too_long(self, context: DownloadContext, worker: Worker) -> None:
        """
        Check for NT (Windows) path length issues and handle them.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
        Raises:
            Exception: If the path is too long for NT systems.
        """
        if check_nt() and len(context.output_file) > 255:
            worker.message.store(verbose=None, result="CANT SAVE", content="NT PATH TOO LONG")
            worker.message.store(verbose=True, result="", info="URL", content=context.snapshot_url)
            worker.file = "NT PATH TOO LONG TO SAVE FILE"
            raise Exception("NT Path too long to save file")

    def __dl_move_path_or_file(self, context: DownloadContext) -> None:
        """
        Handle cases where output path is a file or output file is a directory.

        Args:
            context (DownloadContext): The download context.
        """
        # case if output_path is a file, move file to temporary name, create output_path and move file into output_path
        if os.path.isfile(context.output_path):
            move_index(existpath=context.output_path)
        else:
            os.makedirs(context.output_path, exist_ok=True)
        # case if output_file is a directory, create file as index.html in this directory
        if os.path.isdir(context.output_file):
            context.output_file = move_index(existfile=context.output_file, filebuffer=context.response_data)

    def __dl_result(self, context: DownloadContext, worker: Worker, result: str) -> bool:
        """
        Store result information and update snapshot file path.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
            result (str): Result status ('SUCCESS', 'EXISTING', etc.).
        Returns:
            bool: Always True (indicates result was processed).
        """
        worker.message.store(
            verbose=True, result=result, content=f"{context.response_status} {context.response_status_message}"
        )
        worker.message.store(verbose=False, result=result)
        worker.message.store(verbose=True, result="", info="URL", content=context.snapshot_url)
        worker.message.store(verbose=True, result="", info="FILE", content=context.output_file)
        worker.snapshot.file = context.output_file
        return True

    def __dl_fail(self, context: DownloadContext, worker: Worker) -> bool:
        """
        Handle failed download attempts and store failure information.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
        Returns:
            bool: Always False (indicates failure was processed).
        """
        worker.message.store(
            verbose=None, result="UNKNOWN", content=f"{context.response_status} {context.response_status_message}"
        )
        worker.message.store(verbose=True, result="", info="URL", content=context.snapshot_url)
        return False

    def __download_response(self, context: DownloadContext, worker: Worker) -> None:
        """
        Send HTTP GET request and store response data in the context.

        Args:
            context (DownloadContext): The download context.
            worker (Worker): The worker instance.
        """
        worker.connection.request("GET", context.encoded_download_url, headers=context.headers)
        context.response = worker.connection.getresponse()
        context.response_data = context.response.read()
        context.response_status = context.response.status

        # decompress before sniff
        if context.response.getheader("Content-Encoding") == "gzip":
            try:
                context.response_data = gzip.decompress(context.response_data)
            except BadGzipFile:
                vb.write(
                    verbose=None,
                    content=f"Worker: {worker.id} - GZIP DECOMPRESS SKIPPED - {context.snapshot_url}",
                )
