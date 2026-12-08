"""全局路径与凭据管理"""
import json
import os
import re
import threading
import time
from collections import OrderedDict

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
RESULTS_DIR = os.path.join(DATA_DIR, "results")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
CRED_PATH = os.path.join(DATA_DIR, "credentials.json")
CRED_KEY_PATH = os.path.join(DATA_DIR, ".cred_key")
SCENES_PATH = os.path.join(DATA_DIR, "scenes.json")
APP_SETTINGS_PATH = os.path.join(DATA_DIR, "app_settings.json")
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")

for d in (DATA_DIR, DOWNLOAD_DIR, RESULTS_DIR, UPLOAD_DIR):
    os.makedirs(d, exist_ok=True)

_cred_lock = threading.Lock()

# 凭据字段 -> 覆盖它的环境变量（环境变量非空时优先，配置文件不再回显）
CRED_ENV = {
    "sentinel_username": "RS_SENTINEL_USERNAME",
    "sentinel_password": "RS_SENTINEL_PASSWORD",
    "landsat_username": "RS_LANDSAT_USERNAME",
    "landsat_token": "RS_LANDSAT_TOKEN",
}


def _cred_fernet():
    """密钥优先取 RS_CRED_KEY，否则用 data/.cred_key（0600）自动持久化"""
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    key = (os.environ.get("RS_CRED_KEY") or "").strip()
    if key:
        return Fernet(key.encode())
    try:
        if os.path.exists(CRED_KEY_PATH) and os.path.getsize(CRED_KEY_PATH) > 0:
            with open(CRED_KEY_PATH, "r", encoding="utf-8") as f:
                key = f.read().strip()
        else:
            key = Fernet.generate_key().decode()
            tmp = CRED_KEY_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(key)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, CRED_KEY_PATH)
            try:
                os.chmod(CRED_KEY_PATH, 0o600)
            except OSError:
                pass
        return Fernet(key.encode())
    except Exception:
        return None


def _read_cred_file() -> dict:
    if not os.path.exists(CRED_PATH):
        return {}
    try:
        with open(CRED_PATH, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return {}
        if raw.startswith("ENC:"):
            fernet = _cred_fernet()
            if fernet is None:
                return {}
            import base64
            obj = json.loads(fernet.decrypt(base64.urlsafe_b64decode(raw[4:])))
            return obj if isinstance(obj, dict) else {}
        obj = json.loads(raw)
        if isinstance(obj, dict) and _cred_fernet() is not None:
            # 存量明文文件：读取时平滑迁移为加密存储（幂等）
            try:
                save_credentials(obj)
            except Exception:
                pass
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def load_credentials() -> dict:
    """读取凭据：文件（Fernet 加密或旧明文）+ 非空环境变量覆盖；旧明文自动迁移加密"""
    creds = _read_cred_file()
    for field, env in CRED_ENV.items():
        v = (os.environ.get(env) or "").strip()
        if v:
            creds[field] = v
    return creds


def credential_states() -> dict:
    """给前端的凭据状态：只回布尔标志，不回明文/掩码"""
    file_creds = _read_cred_file()
    states = {}
    for field, env in CRED_ENV.items():
        states[field + "_set"] = bool(file_creds.get(field) or os.environ.get(env))
        states[field + "_env"] = bool((os.environ.get(env) or "").strip())
    return states


def save_credentials(creds: dict) -> None:
    """原子写入凭据：Fernet 加密（密钥来自环境变量或 0600 本地密钥文件）"""
    with _cred_lock:
        # 环境变量覆盖的字段不落盘，避免误以为修改生效
        data = {k: v for k, v in creds.items()
                if not (os.environ.get(CRED_ENV.get(k, "")) or "").strip()}
        payload = json.dumps(data, ensure_ascii=False).encode()
        fernet = _cred_fernet()
        if fernet is not None:
            import base64
            text = "ENC:" + base64.urlsafe_b64encode(fernet.encrypt(payload)).decode()
        else:
            text = payload.decode()       # 无 cryptography 时退回明文（权限仍为 0600）
        tmp = CRED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass                      # 某些平台不支持 chmod，不影响功能
        os.replace(tmp, CRED_PATH)
        try:
            os.chmod(CRED_PATH, 0o600)
        except OSError:
            pass


# ---------------- 应用设置（下载路径 / 默认下载格式） ----------------
_settings_lock = threading.Lock()

# 支持的下载格式（与前端下拉一致）
FORMATS = {
    "sentinel": {
        "bands": "仅指数所需波段（JP2，体积最小）",
        "tif": "仅所需波段并转为 GeoTIFF（.tif，兼容 ArcGIS/QGIS）",
        "full": "完整产品包（官方 ZIP，含全部波段与元数据）",
    },
    "landsat": {
        "bands": "精简波段（指数所需 SR_B2-7 / ST_B10 / QA_PIXEL，体积最小）",
        "full": "完整产品包（全部文件；主通道为官方 ZIP，备用通道为逐文件）",
    },
}


def load_app_settings() -> dict:
    if not os.path.exists(APP_SETTINGS_PATH):
        return {}
    try:
        with open(APP_SETTINGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_app_settings(patch: dict) -> dict:
    with _settings_lock:
        data = load_app_settings()
        data.update({k: v for k, v in patch.items() if v is not None})
        tmp = APP_SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, APP_SETTINGS_PATH)
    return data


def normalize_dir(path: str) -> str:
    """校验并创建目录，返回绝对路径；不可用时抛 ValueError"""
    raw = (path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("路径不能为空")
    p = os.path.abspath(os.path.expanduser(raw))
    if os.path.exists(p) and not os.path.isdir(p):
        raise ValueError(f"该路径是文件而不是文件夹：{p}")
    try:
        os.makedirs(p, exist_ok=True)
    except Exception as e:
        raise ValueError(f"无法创建目录：{e}")
    probe = os.path.join(p, ".rs_write_test")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
    except OSError as e:
        raise ValueError(f"目录不可写：{e}")
    try:
        os.remove(probe)
    except BaseException:
        # 删除探针文件失败（安全钩子拦截批量删除、文件被占用等）并不代表目录不可写：
        # 探针已成功写入即证明有写权限，这里只做尽力清理，避免误判导致接口 500
        pass
    return p


def get_download_root() -> str:
    """当前下载根目录（失效时回落到默认目录）"""
    s = load_app_settings()
    root = s.get("download_root") or DOWNLOAD_DIR
    try:
        os.makedirs(root, exist_ok=True)
    except Exception:
        return DOWNLOAD_DIR
    return root


def set_download_root(path: str) -> str:
    p = normalize_dir(path)
    save_app_settings({"download_root": p})
    return p


def get_results_root() -> str:
    """指数处理结果的输出根目录（失效时回落到默认目录）

    输出结构：<根目录>/<场景ID>/<指数>/<指数>.tif + 预览图 + stats.json
    """
    s = load_app_settings()
    root = s.get("results_root") or RESULTS_DIR
    try:
        os.makedirs(root, exist_ok=True)
    except Exception:
        return RESULTS_DIR
    return root


def set_results_root(path: str) -> str:
    p = normalize_dir(path)
    save_app_settings({"results_root": p})
    return p


def get_default_format(source: str) -> str:
    """定时任务等场景使用的默认下载格式"""
    s = load_app_settings()
    fmt = (s.get("download_format") or {}).get(source)
    options = FORMATS.get(source, {})
    return fmt if fmt in options else next(iter(options), "bands")


def set_default_format(source: str, fmt: str) -> None:
    if fmt not in FORMATS.get(source, {}):
        raise ValueError(f"不支持的下载格式：{fmt}")
    s = load_app_settings()
    formats = s.get("download_format") or {}
    formats[source] = fmt
    save_app_settings({"download_format": formats})


# ---------------- 临时边界（AOI）：只存内存，不落盘 ----------------
# 边界文件属于一次性入参：解析出的多边形仅缓存在进程内存里，供当次检索、
# 指数处理、时序分析使用；TTL 到期、用户点「移除」或服务重启即释放，
# 不会在 data/ 下留下任何几何文件（重启后需重新上传）。
_AOI_RE = re.compile(r"^[a-f0-9]{6,32}$")
AOI_TTL = 6 * 3600            # 临时边界保留时长（秒）
AOI_MAX = 6                   # 同时保留上限，超出按最久未用淘汰
_aoi_lock = threading.Lock()
_aoi_store: "OrderedDict[str, dict]" = OrderedDict()


def _aoi_purge_locked() -> None:
    """清掉超过 TTL 的临时边界（调用方需已持有 _aoi_lock）"""
    now = time.time()
    for aid in [k for k, v in _aoi_store.items()
                if now - float(v.get("created_ts") or 0) > AOI_TTL]:
        _aoi_store.pop(aid, None)


def save_aoi(meta: dict, geojson: dict) -> dict:
    """把解析后的边界几何放入内存缓存（临时使用，不写磁盘）"""
    payload = {**meta, "geojson": geojson, "temp": True,
               "created_ts": time.time(), "expires_in": AOI_TTL}
    with _aoi_lock:
        _aoi_store[payload["id"]] = payload
        _aoi_store.move_to_end(payload["id"])
        _aoi_purge_locked()
        while len(_aoi_store) > AOI_MAX:
            _aoi_store.popitem(last=False)
    return payload


def load_aoi(aoi_id: str) -> dict | None:
    """按 id 取临时边界（id 非法、已过期或已释放返回 None）"""
    if not aoi_id or not _AOI_RE.match(str(aoi_id)):
        return None
    with _aoi_lock:
        _aoi_purge_locked()
        rec = _aoi_store.get(str(aoi_id))
        if rec is None:
            return None
        _aoi_store.move_to_end(str(aoi_id))
        return rec


def drop_aoi(aoi_id: str) -> bool:
    """主动释放一个临时边界，返回是否命中"""
    if not aoi_id or not _AOI_RE.match(str(aoi_id)):
        return False
    with _aoi_lock:
        return _aoi_store.pop(str(aoi_id), None) is not None


def aoi_cache_info() -> dict:
    with _aoi_lock:
        _aoi_purge_locked()
        return {"count": len(_aoi_store), "max": AOI_MAX, "ttl_seconds": AOI_TTL}


# ---------------- 场景注册表 ----------------
# 用可重入锁：load / 修改 / save 必须在同一把锁内完成，否则并发 upsert
# 会出现 read-modify-write 竞态，后写者覆盖先写者的场景。
_scenes_lock = threading.RLock()


def _load_scenes_unlocked() -> list:
    if not os.path.exists(SCENES_PATH):
        return []
    try:
        with open(SCENES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_scenes_unlocked(scenes: list) -> None:
    tmp = SCENES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(scenes, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SCENES_PATH)


def load_scenes() -> list:
    with _scenes_lock:
        return _load_scenes_unlocked()


def save_scenes(scenes: list) -> None:
    with _scenes_lock:
        _save_scenes_unlocked(scenes)


def update_scenes(fn) -> list:
    """原子地「读取 -> 修改 -> 落盘」：fn(scenes) 返回新列表，返回 None 表示不改动"""
    with _scenes_lock:
        scenes = _load_scenes_unlocked()
        updated = fn(scenes)
        if updated is None:
            return scenes
        _save_scenes_unlocked(updated)
        return updated


def upsert_scene(scene: dict) -> None:
    def _fn(scenes: list) -> list:
        out = [s for s in scenes if s.get("scene_id") != scene["scene_id"]]
        out.append(scene)
        return out
    update_scenes(_fn)


def get_scene(scene_id: str) -> dict | None:
    for s in load_scenes():
        if s["scene_id"] == scene_id:
            return s
    return None


def remove_scene(scene_id: str) -> bool:
    state = {"removed": False}

    def _fn(scenes: list) -> list | None:
        remaining = [s for s in scenes if s.get("scene_id") != scene_id]
        state["removed"] = len(remaining) != len(scenes)
        return remaining if state["removed"] else None
    update_scenes(_fn)
    return state["removed"]
