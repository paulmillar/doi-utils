#!/usr/bin/env python3
#
#  Generate a metalink file for a WebDAV directory.  This script also
#  supports extracting checksum information.
#
#  To install dependency:
#
#      pip install webdavclient3

from webdav3.client import Client
import http.client
import xml.etree.cElementTree as ET
import base64
import logging
import sys
import argparse
from urllib.parse import urlparse, quote, unquote
from collections import deque
import time
from functools import wraps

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
    """ An abstract class that supports walks a WebDAV
    endpoint, starting at a specific directory.  It is
    intended to allow specialisation.
    """

    dcache_checksums_qname = {
        'namespace': "http://www.dcache.org/2013/webdav",
        'name': "Checksums",
    }

    def __init__(self, args):
        logging.basicConfig()

        parsed_url = urlparse(args.url)
        if parsed_url.scheme == "davs":
            parsed_url.scheme = "https"
        if parsed_url.scheme != "https":
            raise Exception('Bad scheme \"%s\" (perhaps "https"?)' % parsed_url.scheme)

        path = unquote(parsed_url.path).removesuffix("/")
        if len(path) <= 1 or not path.endswith("/"):
            self.start_path = path
        else:
            self.start_path = path[:-1]

        self.prefix = parsed_url.scheme + "://" + parsed_url.netloc
        self.client = self._build_client(parsed_url)

        if args.http_headers:
            print("Enabling HTTP header tracking.")
            http.client.HTTPConnection.debuglevel = 1
            logging.getLogger().setLevel(logging.DEBUG)
            requests_log = logging.getLogger("urllib3")
            requests_log.setLevel(logging.DEBUG)
            requests_log.propagate = True

        if args.connection_pool:
            #http.client.HTTPConnection.debuglevel = 1
            logging.getLogger("urllib3.connectionpool").setLevel(logging.DEBUG)

        # FIFO queues
        self.pending_files = deque()
        self.pending_dirs = deque([self.start_path])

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
                raise Exception('Missing \':\' in URL\'s userinfo \"%s\"' % userinfo[0])
            if not credential [1]:
                username_without_password = credential [0]
            else:
                options["webdav_login"] = credential [0]
                options["webdav_password"] = credential [1]

        client = Client(options)

        # Work around a limitation of the webdav client
        #
        # https://github.com/ezhov-evgeny/webdav-client-python-3/issues/123
        #
        if username_without_password:
            client.session.auth = (username_without_password, "")

        return client

    def start(self):
        print("Scanning directories...")
        # Process all directories
        while self.pending_dirs:
            path = self.pending_dirs.popleft()
            self._processDir(path)

        # Process all files
        print("Scanning files...")
        while self.pending_files:
            item = self.pending_files.popleft()
            print("    processing: " + item["path"])
            self._processFile(item)


    def _addDcacheChecksums(self, item, file):
        checksums = self.client.get_property(item["path"], self.dcache_checksums_qname);
        if checksums:
            for checksum in checksums.split(","):
                (alg,value) = checksum.split("=", 1);
                if alg == "md5":
                    value = base64.b64decode(value).hex()
                ET.SubElement(file, "hash", type=alg).text = value

    @retry_on_exception(max_attempts=3, delay=0.5, exceptions=(ConnectionError, TimeoutError))
    def _processFile(self, item):
        abs_path = item["path"]
        url = self.prefix + quote(abs_path)
        rel_path = abs_path[1+len(self.start_path):]
        size = item["size"]
        checksums = self._buildChecksums(abs_path)
        self.acceptFile(url, abs_path, rel_path, size, checksums)

    def _buildChecksums(self, path):
        property_checksums = self.client.get_property(path, self.dcache_checksums_qname);
        checksums = {}
        if property_checksums:
            for checksum in property_checksums.split(","):
                (alg,value) = checksum.split("=", 1);
                checksums[alg] = base64.b64decode(value).hex()
        return checksums


    @retry_on_exception(max_attempts=3, delay=0.5, exceptions=(ConnectionError, TimeoutError))
    def _processDir(self, dir):
        print("Processing dir " + dir)
        self.acceptDirectory(dir)
        result = self.client.list(dir, get_info=True)

        for item in result:

            #  Avoid loops if WebDAV server returns information about the parent
            if item["path"] == dir:
                continue

            isDir = item["isdir"]
            if isDir:
                child_path = item["path"]
                self.pending_dirs.append(child_path)
            else:
                self.pending_files.append(item)

    def acceptFile(self, url, abs_path, rel_path, size, checksums):
        pass

    def acceptDirectory(self, abs_path):
        pass


class MetalinkFileWalker(AbstractFileWalker):
    """ A class that walks a WebDAV endpoint, starting at a
    specific directory.  It building a metalink description
    of the available files.
    """

    xml_namespace="urn:ietf:params:xml:ns:metalink"

    def __init__(self, args):
        super().__init__(args)
        ET.register_namespace('', self.xml_namespace)
        self.root = ET.Element("{%s}metalink" % self.xml_namespace)
        self.output = args.output [0] if args.output else (self.start_path[1:].replace("/","_") + ".meta4")
        self.location = args.location [0] if args.location else None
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
        tree.write(self.output, xml_declaration=True)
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

    args = parser.parse_args()
    walker = MetalinkFileWalker(args)
    walker.start()
    walker.printTree()
    walker.printSummary()

if __name__ == "__main__":
    main(sys.argv[1:])
