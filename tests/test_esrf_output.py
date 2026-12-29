import contextlib
import importlib.util
import io
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

SCRIPT = Path(__file__).resolve().parents[1] / 'bin' / 'ESRF-doi-to-metalink.py'
SPEC = importlib.util.spec_from_file_location('esrf', SCRIPT)
esrf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(esrf)
NS = {'m': 'urn:ietf:params:xml:ns:metalink'}


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp.name)

    def invoke(self, args, names):
        datasets = [{'id': i, 'name': name} for i, name in enumerate(names)]
        datafiles = [{'Datafile': {'id': 1, 'name': '/example.txt',
                                  'fileSize': 10, 'location': 'test'}}]
        def response(value):
            r = Mock()
            r.json.return_value = value
            return r
        output = io.StringIO()
        with patch.object(sys, 'argv', [str(SCRIPT), *args, 'doi:10.1/test']), \
             patch.object(esrf.requests, 'post', return_value=response({'sessionId': 'test'})), \
             patch.object(esrf.requests, 'get', side_effect=[response(datasets)] + [response(datafiles) for _ in datasets]), \
             contextlib.redirect_stdout(output):
            esrf.main()
        return output.getvalue()

    def test_default_filename_is_preserved(self):
        output = self.invoke([], ['dataset'])
        self.assertIn('Wrote dataset metalink: dataset.meta4', output)
        self.assertEqual(ET.parse('dataset.meta4').find('m:file', NS).get('name'), 'example.txt')

    def test_explicit_filename(self):
        Path('output').mkdir()
        output = self.invoke(['--output', 'output/chosen file.meta4'], ['dataset'])
        self.assertIn('Wrote dataset metalink: output/chosen file.meta4', output)
        self.assertTrue(Path('output/chosen file.meta4').is_file())
        self.assertFalse(Path('dataset.meta4').exists())

    def test_existing_directory_keeps_multiple_filenames(self):
        Path('output').mkdir()
        output = self.invoke(['-o', 'output'], ['first', 'second'])
        self.assertEqual(sorted(p.name for p in Path('output').iterdir()), ['first.meta4', 'second.meta4'])
        self.assertIn('Wrote dataset metalink: output/first.meta4', output)
        self.assertIn('Wrote dataset metalink: output/second.meta4', output)
        self.assertFalse(Path('first.meta4').exists())

    def test_multiple_datasets_cannot_overwrite_single_file(self):
        Path('chosen.meta4').write_text('existing')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            self.invoke(['--output', 'chosen.meta4'], ['first', 'second'])
        self.assertEqual(error.exception.code, 2)
        self.assertIn('existing directory', stderr.getvalue())
        self.assertEqual(Path('chosen.meta4').read_text(), 'existing')
        self.assertFalse(Path('first.meta4').exists())

    def test_directory_rejects_invalid_dataset_name_before_writing(self):
        Path('output').mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            self.invoke(['-o', 'output'], ['first', '../escape'])
        self.assertEqual(error.exception.code, 2)
        self.assertIn('dataset name', stderr.getvalue())
        self.assertEqual(list(Path('output').iterdir()), [])
        self.assertFalse(Path('escape.meta4').exists())

    def test_directory_rejects_duplicate_dataset_names(self):
        Path('output').mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            self.invoke(['-o', 'output'], ['same', 'same'])
        self.assertEqual(error.exception.code, 2)
        self.assertIn('duplicate dataset names', stderr.getvalue())
        self.assertEqual(list(Path('output').iterdir()), [])

    def test_generated_filename_does_not_follow_symlink(self):
        Path('output').mkdir()
        target = Path('outside.meta4').resolve()
        target.write_text('existing')
        try:
            Path('output/second.meta4').symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('symbolic links unavailable')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            self.invoke(['-o', 'output'], ['first', 'second'])
        self.assertEqual(error.exception.code, 2)
        self.assertIn('symbolic link', stderr.getvalue())
        self.assertEqual(target.read_text(), 'existing')
        self.assertFalse(Path('output/first.meta4').exists())


if __name__ == '__main__':
    unittest.main()
