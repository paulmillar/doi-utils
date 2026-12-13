#!/usr/bin/env python3
#
#  Generate a metalink file for a WebDAV directory.  This script also
#  supports extracting checksum information concurrently.
#
#  To install dependency:
#
#      pip install webdavclient3

from webdav3.client import Client
from requests.adapters import HTTPAdapter
import http.client
import xml.etree.cElementTree as ET
import base64
import logging
import sys
import argparse
from urllib.parse import urlparse, quote, unquote
import time
from functools import wraps
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED, as_completed
import threading


def retry_on_exception(max_attempts: int = 3, delay: float = 1.0, exceptions=(Exception,)):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    if attempt == max_attempts - 1:
                        raise  # Preserves the exact original traceback
                    time.sleep(delay * (2 ** attempt))  # Simple exponential backoff
        return wrapper
    return decorator


class AbstractFileWalker:
    """ An abstract class that walks a WebDAV endpoint concurrently,
    starting at a specific directory.  It is intended to allow specialisation.
    """

    dcache_checksums_qname = {
        'namespace': "http://www.dcache.org/2013/webdav",
        'name': "Checksums",
    }

    def __init__(self, args):
        logging.basicConfig()

        parsed_url = urlparse(args.url)
        if parsed_url.scheme == "davs":
            parsed_url = parsed_url._replace(scheme="https")
        if parsed_url.scheme != "https":
            raise Exception('Bad scheme "%s" (perhaps "https"?)' % parsed_url.scheme)

        path = unquote(parsed_url.path).removesuffix("/")
        if len(path) <= 1 or not path.endswith("/"):
            self.start_path = path
        else:
            self.start_path = path[:-1]

        self.workers = args.workers
        self.prefix = parsed_url.scheme + "://" + parsed_url.netloc
        self.client = self._build_client(parsed_url)
        self._lock = threading.Lock()

        if args.http_headers:
            print("Enabling HTTP header tracking.")
            http.client.HTTPConnection.debuglevel = 1
            logging.getLogger().setLevel(logging.DEBUG)
            requests_log = logging.getLogger("urllib3")
            requests_log.setLevel(logging.DEBUG)
            requests_log.propagate = True

        if args.connection_pool:
            logging.getLogger("urllib3.connectionpool").setLevel(logging.DEBUG)

    def _build_client(self, parsed_url):
        options = {}
        username_without_password = None
        userinfo = parsed_url.netloc.split("@", 1)
        if len(userinfo) == 1:
            options["webdav_hostname"] = parsed_url.scheme + "://" + parsed_url.netloc
        else:
            options["webdav_hostname"] = parsed_url.scheme + "://" + userinfo[1]
            credential = userinfo[0].split(":", 1)
            if len(credential) == 1:
                raise Exception('Missing \':\' in URL\'s userinfo "%s"' % userinfo[0])
            if not credential[1]:
                username_without_password = credential[0]
            else:
                options["webdav_login"] = credential[0]
                options["webdav_password"] = credential[1]

        client = Client(options)

        # Expand urllib3 connection pool to match worker concurrency
        adapter = HTTPAdapter(pool_connections=self.workers, pool_maxsize=self.workers)
        client.session.mount("https://", adapter)
        client.session.mount("http://", adapter)

        # Work around a limitation of the webdav client
        #
        # https://github.com/ezhov-evgeny/webdav-client-python-3/issues/123
        #
        if username_without_password:
            client.session.auth = (username_without_password, "")

        return client

    def start(self):
        print(f"Scanning directories with {self.workers} workers...")
        all_files = []

        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            # 1. Parallel Breadth-First Directory Traversal
            dir_futures = {executor.submit(self._processDir, self.start_path)}

            while dir_futures:
                done, dir_futures = wait(dir_futures, return_when=FIRST_COMPLETED)
                for future in done:
                    current_dir, subdirs, files = future.result()
                    self.acceptDirectory(current_dir)
                    all_files.extend(files)
                    for subdir in subdirs:
                        dir_futures.add(executor.submit(self._processDir, subdir))

            # Sort files by path for deterministic output ordering
            all_files.sort(key=lambda item: item["path"])

            # 2. Parallel File Metadata & Checksum Lookups
            print(f"Scanning {len(all_files)} files...")
            file_futures = [executor.submit(self._processFile, item) for item in all_files]

            # Iterate in submission order (preserving sorted paths) while executing concurrently
            for future in file_futures:
                url, abs_path, rel_path, size, checksums = future.result()
                self.acceptFile(url, abs_path, rel_path, size, checksums)

    def _addDcacheChecksums(self, item, file):
        checksums = self.client.get_property(item["path"], self.dcache_checksums_qname)
        if checksums:
            for checksum in checksums.split(","):
                (alg, value) = checksum.split("=", 1)
                if alg == "md5":
                    value = base64.b64decode(value).hex()
                ET.SubElement(file, "hash", type=alg).text = value

    @retry_on_exception(max_attempts=3, delay=0.5, exceptions=(ConnectionError, TimeoutError))
    def _processFile(self, item):
        abs_path = item["path"]
        with self._lock:
            print("    processing: " + abs_path)
        url = self.prefix + quote(abs_path)
        rel_path = abs_path[1 + len(self.start_path):]
        size = item["size"]
        checksums = self._buildChecksums(abs_path)
        return (url, abs_path, rel_path, size, checksums)

    def _buildChecksums(self, path):
        property_checksums = self.client.get_property(path, self.dcache_checksums_qname)
        checksums = {}
        if property_checksums:
            for checksum in property_checksums.split(","):
                (alg, value) = checksum.split("=", 1)
                checksums[alg] = base64.b64decode(value).hex()
        return checksums

    @retry_on_exception(max_attempts=3, delay=0.5, exceptions=(ConnectionError, TimeoutError))
    def _processDir(self, dir_path):
        with self._lock:
            print("Processing dir " + dir_path)
        result = self.client.list(dir_path, get_info=True)

        subdirs = []
        files = []
        for item in result:
            # Avoid loops if WebDAV server returns information about the parent
            if item["path"] == dir_path:
                continue

            if item["isdir"]:
                subdirs.append(item["path"])
            else:
                files.append(item)

        return (dir_path, subdirs, files)

    def acceptFile(self, url, abs_path, rel_path, size, checksums):
        pass

    def acceptDirectory(self, abs_path):
        pass


class MetalinkFileWalker(AbstractFileWalker):
    """ A class that walks a WebDAV endpoint, starting at a
    specific directory.  It builds a metalink description
    of the available files.
    """

    xml_namespace = "urn:ietf:params:xml:ns:metalink"

    def __init__(self, args):
        super().__init__(args)
        ET.register_namespace('', self.xml_namespace)
        self.root = ET.Element("{%s}metalink" % self.xml_namespace)
        self.output = args.output[0] if args.output else (self.start_path[1:].replace("/", "_") + ".meta4")
        self.location = args.location[0] if args.location else None
        self.nFiles = 0
        self.nDirs = 0
        self.totalSize = 0

    def acceptFile(self, url, abs_path, rel_path, size, checksums):
        file = ET.SubElement(self.root, "file", name=rel_path)

        urlElement = ET.SubElement(file, "url", priority="1")
        urlElement.text = url
        if self.location:
            urlElement.set("location", self.location)

        ET.SubElement(file, "size").text = size
        for alg, value in checksums.items():
            ET.SubElement(file, "hash", type=alg).text = value
        self.nFiles += 1
        self.totalSize += int(size)

    def acceptDirectory(self, abs_path):
        self.nDirs += 1

    def printTree(self):
        tree = ET.ElementTree(self.root)
        tree.write(self.output, xml_declaration=True, encoding="utf-8")
        print("Wrote dataset metalink: %s" % self.output)

    def printSummary(self):
        print("\nSummary:")
        print("    Number of files: %d" % self.nFiles)
        print("    Number of directories: %d" % self.nDirs)
        print("    Data size: %s" % format_bytes(self.totalSize))


def format_bytes(size_bytes: int) -> str:
    """Convert raw bytes into a human-readable string (base 1024)."""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(size_bytes) < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} EiB"


def main(argv):
    parser = argparse.ArgumentParser(description='Walk a WebDAV server, building metalink file.')
    parser.add_argument('url', metavar='URL', help='the URL of the WebDAV server.  This URL may contain username and password information, which will be copied into individual file URLs.')

    parser.add_argument('-o', '--output', nargs=1, metavar='FILE',
                        help="the name of the filename, which should have the '.meta4' extension.  If not specified then an auto-generated filename is used.")

    parser.add_argument("--http-headers", action="store_true",
                        help="Show HTTP headers.")

    parser.add_argument("--connection-pool", action="store_true",
                        help="Show connection pool diagnostics.")

    parser.add_argument('--location', nargs=1, metavar='COUNTRY',
                        help="The country within which the WebDAV server resides.  COUNTRY is an ISO 3166-1 2-alpha code.")

    parser.add_argument('-w', '--workers', type=int, default=10,
                        help="Number of concurrent WebDAV worker threads (default: 10).")

    args = parser.parse_args()
    walker = MetalinkFileWalker(args)
    walker.start()
    walker.printTree()
    walker.printSummary()

if __name__ == "__main__":
    main(sys.argv[1:])