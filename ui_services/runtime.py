"""Configure the dedicated local UI process before importing the CLI modules."""
import os
import winreg

REQUIRED_KEYS = {"search": ("TAVILY_API_KEY", "DEEPSEEK_API_KEY"), "mail": ("DEEPSEEK_API_KEY",)}


def missing_keys(operation):
    return [name for name in REQUIRED_KEYS.get(operation, ()) if not os.getenv(name, "").strip()]


def _windows_environment(name):
    # An already running server may have inherited an older environment block.
    for hive, path in ((winreg.HKEY_CURRENT_USER, "Environment"),
                       (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(hive, path) as key:
                value, kind = winreg.QueryValueEx(key, name)
        except (FileNotFoundError, PermissionError):
            continue
        if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value.strip():
            return value.strip()
    return ""

def configure():
    for name in missing_keys("search"):
        value = _windows_environment(name)
        if value:
            os.environ[name] = value
    os.environ.update(LEAD_RESEARCH_WEB_UI="1",LLM_PROVIDER="openai_compat",
                      OPENAI_BASE_URL="https://api.deepseek.com",LLM_MODEL="deepseek-flash",
                      PRICE_INPUT_PER_MTOK="0.30",PRICE_OUTPUT_PER_MTOK="1.20")
    # The existing OpenAI-compatible client expects this server-side alias.
    os.environ["OPENAI_API_KEY"]=os.environ.get("DEEPSEEK_API_KEY","")
