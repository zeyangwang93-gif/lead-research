"""Windows console launcher used by start_web_ui.bat."""
import os
import socket
import subprocess
import sys
import time
import webbrowser
from urllib.request import ProxyHandler,build_opener
from pathlib import Path

ROOT=Path(__file__).resolve().parent
URL="http://127.0.0.1:8501"

def main():
    from database_safety import configured_root, isolated_root, testing
    fixture=os.getenv("LEAD_UI_BROWSER_FIXTURE")
    if fixture and "LEAD_UI_TEST_WORKSPACE" not in os.environ:
        os.environ["LEAD_UI_TEST_WORKSPACE"]=str(isolated_root(fixture))
    if testing():
        root=configured_root()
        if not fixture and sys.argv[1:]!=["--upgrade-workspace"]:
            raise ValueError("离线浏览器启动须明确指定 LEAD_UI_BROWSER_FIXTURE")
    if sys.argv[1:]==["--upgrade-workspace"]:
        from ui_services.workspace import Workspace
        ws=Workspace(root) if testing() else Workspace()
        ws.upgrade()
        print(f"工作区结构已就绪：{ws.db}",flush=True)
        return 0
    if sys.argv[1:]:
        raise ValueError("Unknown launcher arguments")
    port=8517 if fixture else 8501
    url=f"http://127.0.0.1:{port}"
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            probe.bind(("127.0.0.1",port))
    except OSError:
        print(f"端口 {port} 已被占用。请检查已打开的工作台或关闭占用此端口的应用。",flush=True)
        return 1
    args=[sys.executable,"-X","utf8","-m","streamlit","run",str(ROOT/"web_ui.py"),"--server.address","127.0.0.1",
          "--server.port","8501","--server.headless","true","--browser.gatherUsageStats","false"]
    if fixture:
        root=Path(fixture).resolve()
        if root.parent!=ROOT/"results"/"ui_acceptance":
            raise ValueError("验收副本须位于独立验收目录")
        args=[sys.executable,"-X","utf8",str(ROOT/"tests/browser_ui_server.py"),str(root)]
    proc=subprocess.Popen(args,cwd=ROOT,env={**os.environ,"PYTHONIOENCODING":"utf-8:backslashreplace"})
    try:
        opener=build_opener(ProxyHandler({}))
        for _ in range(300):
            if proc.poll() is not None:
                print("服务启动失败，请查看上方日志。",flush=True)
                return proc.returncode or 1
            try:
                with opener.open(url+"/_stcore/health",timeout=0.5) as resp:
                    if resp.status==200:
                        break
            except OSError:
                pass
            time.sleep(0.2)
        else:
            print("等待本机服务启动超时。",flush=True)
            return 1
        print("工作台已启动。备用访问地址 "+url+" 。关闭服务请按 Ctrl+C。",flush=True)
        if fixture:
            chrome=Path(os.environ["ProgramFiles"])/"Google/Chrome/Application/chrome.exe"
            subprocess.Popen([str(chrome),"--headless=new","--no-first-run","--disable-background-networking",
                              "--disable-component-update","--remote-debugging-port=0","--remote-debugging-address=127.0.0.1",
                              "--user-data-dir="+str(root/"chromium"),url])
        else:
            webbrowser.open_new_tab(url)
        return proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()

if __name__=="__main__":
    raise SystemExit(main())
