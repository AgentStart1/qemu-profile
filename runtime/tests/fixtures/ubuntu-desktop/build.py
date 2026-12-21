"""Build a source-free smoke test on the host with the target CPython minor version."""
import argparse
from pathlib import Path
import py_compile
import tempfile
import zipfile


def build(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        modules = []
        for module in ('__main__', 'year_window'):
            source = Path(__file__).with_name(module + '.py')
            compiled = Path(temporary) / (module + '.pyc')
            py_compile.compile(str(source), str(compiled), dfile=source.name, doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            modules.append(compiled)
        with zipfile.ZipFile(output, 'x') as archive:
            for compiled in modules:
                archive.writestr(zipfile.ZipInfo(compiled.name), compiled.read_bytes())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    build(parser.parse_args().output)
