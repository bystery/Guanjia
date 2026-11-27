"""Application-level setup shared by the first MCP connection and the picker."""
from . import runtime_config
from pathlib import Path
from .backend_runtime import NODE
from .backends import REGISTRY
from .install_paths import probe, InstallPath, windows_install_candidates, _existing, _saved, _settings_file


BROWSER_EXE = InstallPath("GUANJIA_BROWSER_EXECUTABLE", "", commands=("chrome", "msedge"),
    candidates=(*windows_install_candidates("Google/Chrome", "Application/chrome.exe"),
                *windows_install_candidates("Microsoft/Edge", "Application/msedge.exe")))


def manual_paths(overrides: dict) -> dict:
    if not isinstance(overrides, dict) or not overrides:
        raise ValueError("请指定有效安装路径")
    settings = {NODE.key: NODE, BROWSER_EXE.key: BROWSER_EXE}
    for adapter in REGISTRY.values():
        settings.update((item.key, item) for item in adapter.install_paths)
    verified = {}
    for key, value in overrides.items():
        if key not in settings or not isinstance(value, str) or len(value)>4096:
            raise ValueError("不是支持的配置项，或安装路径值无效")
        candidate = value.strip().strip('"')
        resolved = _existing(candidate)
        if not resolved:
            # A user may supply the product root rather than an internal .exe.
            # Search only a fixed set of typical subdirs and known executable
            # names to avoid executing an arbitrary binary from that folder.
            root = Path(candidate).expanduser()
            if not root.is_absolute() or not root.is_dir():
                raise ValueError("安装路径不存在；请选择安装根目录或可执行文件")
            spec = settings[key]
            executable_names = {Path(path).name for path in spec.candidates if Path(path).suffix.lower()=='.exe'}
            executable_names.update(Path(spec.default).name for _ in [0] if Path(spec.default).suffix.lower()=='.exe')
            executable_names.update((name if name.lower().endswith('.exe') else name+'.exe') for name in spec.commands)
            if key==BROWSER_EXE.key:
                executable_names = {'chrome.exe','msedge.exe'}
            subdirs = ('', 'bin', 'Application', 'app', 'current', 'resources', 'resources/bin', 'dist', 'versions/current')
            for subdir in subdirs:
                for name in executable_names:
                    resolved = _existing(str(root / subdir / name))
                    if resolved: break
                if resolved: break
            if not resolved:
                raise ValueError("安装根目录中未找到对应程序，请直接选择可执行文件或其所在目录")
        if key == BROWSER_EXE.key and Path(resolved).name.lower() not in ('chrome.exe','msedge.exe'):
            raise ValueError("请选择 Chrome 或 Edge 浏览器可执行文件")
        verified[key] = resolved
    from .storage import file_lock, write_json
    path = _settings_file()
    with file_lock(path.with_suffix('.lock')):
        write_json(path, {**_saved(), **verified})
    return {'manualChanged':sorted(verified)}


def run(*, apply: bool = False, backend: str | None = None) -> dict:
    # Probe a selected executor and only its shared dependencies; global scans
    # remain available for first-run setup. Never include unrelated CLI paths.
    if backend is not None and backend not in REGISTRY:
        raise ValueError("未知执行者")
    if backend is None:
        settings = {NODE.key: NODE, BROWSER_EXE.key: BROWSER_EXE}
        adapters = REGISTRY.values()
    else:
        target = REGISTRY[backend]
        settings = {BROWSER_EXE.key: BROWSER_EXE} if target.reply_only else {NODE.key: NODE}
        adapters = (target,)
    for item in adapters:
        settings.update((entry.key, entry) for entry in item.install_paths)
    return {**runtime_config.host_identity(), **probe(tuple(settings.values()), apply=apply)}
