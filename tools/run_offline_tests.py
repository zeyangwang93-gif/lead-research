"""Run unittest in an explicit private workspace with local-only transports."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from database_safety import install_offline_guard, isolated_root


def setup(root):
    root=isolated_root(root)
    os.environ.update(LEAD_OFFLINE_ROOT=str(root),LEAD_UI_TEST_WORKSPACE=str(root),LEAD_UI_ACCEPTANCE="1")
    attempts=install_offline_guard(root)
    scratch=root/"tmp"
    scratch.mkdir(parents=True,exist_ok=True)
    for key in ("TMPDIR","TEMP","TMP"):
        os.environ[key]=str(scratch)
    tempfile.tempdir=str(scratch)
    return attempts


if __name__=="__mp_main__":
    setup(os.environ["LEAD_OFFLINE_ROOT"])

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace",required=True)
    parser.add_argument("--pattern",default="test*.py")
    parser.add_argument("--log",default="unittest.log",choices=("unittest.log","migration.log"))
    args=parser.parse_args()
    root=isolated_root(args.workspace)
    attempts=setup(root)
    with (root/args.log).open("x",encoding="utf8") as log:
        print("Workspace",root,"PID",os.getpid(),file=log)
        tests=unittest.defaultTestLoader.discover(str(ROOT/"tests"),pattern=args.pattern)
        result=unittest.TextTestRunner(stream=log,verbosity=2).run(tests)
        print("External attempts:",attempts,file=log)
    print(root/args.log,result,"skipped",len(result.skipped),"external attempts",attempts)
    sys.exit(not result.wasSuccessful() or bool(attempts))
