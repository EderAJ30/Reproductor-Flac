import os
import json
import time
import threading
from mutagen.flac import FLAC
from sqlalchemy import delete
from .models import Track
from .database import SessionLocal, DATABASE_URL

BATCH_SIZE = 500
DEFAULT_MUSIC_DIR = "/Volumes/M0SEAJ"


def _settings_file():
    # El archivo de ajustes vive junto a la BD (volumen persistente en Docker)
    if os.getenv("SETTINGS_FILE"):
        return os.getenv("SETTINGS_FILE")
    db_path = DATABASE_URL.split("sqlite:///", 1)[-1] if DATABASE_URL.startswith("sqlite:///") else "."
    return os.path.join(os.path.dirname(db_path) or ".", "settings.json")


SETTINGS_FILE = _settings_file()


def load_music_dir():
    # Prioridad: ruta guardada por el usuario > variable de entorno > valor por defecto
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            path = json.load(f).get("music_dir")
            if path:
                return path
    except (OSError, ValueError):
        pass
    return os.getenv("MUSIC_DIR", DEFAULT_MUSIC_DIR)


def save_music_dir(path):
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE) or ".", exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"music_dir": path}, f)
    except OSError as e:
        print(f"No se pudo guardar la ruta: {e}", flush=True)


class Config:
    MUSIC_DIR = load_music_dir()
    is_scanning = False
    last_status = False
    rescan_pending = False
    progress = {"processed": 0, "added": 0, "updated": 0, "removed": 0}


_scan_lock = threading.Lock()


def is_dir_available(path):
    try:
        return os.path.isdir(path) and len(os.listdir(path)) > 0
    except OSError:
        return False


def get_track_metadata(filepath, filename, stat):
    try:
        audio = FLAC(filepath)
        track_num_raw = audio.get("tracknumber", ["0"])[0]
        try:
            track_num = int(str(track_num_raw).split('/')[0])
        except ValueError:
            track_num = 0

        return dict(
            filename=filename,
            title=audio.get("title", [filename])[0],
            artist=audio.get("artist", ["Desconocido"])[0],
            album=audio.get("album", ["Desconocido"])[0],
            track_number=track_num,
            duration=audio.info.length if hasattr(audio, 'info') else 0.0,
            path=filepath,
            file_size=stat.st_size,
            bit_depth=getattr(audio.info, 'bits_per_sample', 16),
            sample_rate=getattr(audio.info, 'sample_rate', 44100),
            bitrate=getattr(audio.info, 'bitrate', 0),
            added_at=stat.st_mtime,
        )
    except Exception:
        return None


def scan_directory(force_clear=False):
    # Lock atómico: si ya hay un escaneo, se marca uno pendiente y se sale
    if not _scan_lock.acquire(blocking=False):
        Config.rescan_pending = True
        return
    Config.is_scanning = True
    try:
        while True:
            Config.rescan_pending = False
            _run_scan(force_clear)
            force_clear = False
            if not Config.rescan_pending:
                break
    finally:
        Config.is_scanning = False
        _scan_lock.release()


def _run_scan(force_clear):
    music_dir = Config.MUSIC_DIR
    # Si el dispositivo no está montado NO tocamos la BD (evita vaciar la biblioteca)
    if not is_dir_available(music_dir):
        print(f"Ruta no disponible, escaneo omitido: {music_dir}", flush=True)
        return

    Config.progress = {"processed": 0, "added": 0, "updated": 0, "removed": 0}
    progress = Config.progress
    db = SessionLocal()
    try:
        if force_clear:
            print("Limpiando biblioteca para escanear desde 0...", flush=True)
            db.execute(delete(Track))
            db.commit()

        print(f"Iniciando escaneo incremental en {music_dir}...", flush=True)

        # path -> (id, mtime, tamaño) de lo que ya está indexado
        existing = {
            row.path: (row.id, row.added_at, row.file_size)
            for row in db.query(Track.id, Track.path, Track.added_at, Track.file_size)
        }
        seen = set()
        to_insert, to_update = [], []

        def flush():
            if to_insert:
                db.bulk_insert_mappings(Track, to_insert)
                progress["added"] += len(to_insert)
                to_insert.clear()
            if to_update:
                db.bulk_update_mappings(Track, to_update)
                progress["updated"] += len(to_update)
                to_update.clear()
            db.commit()

        for root, dirs, files in os.walk(music_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for file in files:
                if not file.lower().endswith(".flac") or file.startswith("."):
                    continue
                filepath = os.path.join(root, file)
                seen.add(filepath)
                progress["processed"] += 1
                try:
                    stat = os.stat(filepath)
                except OSError:
                    continue

                known = existing.get(filepath)
                if known and known[1] == stat.st_mtime and known[2] == stat.st_size:
                    continue  # Sin cambios: no se vuelve a leer el archivo

                meta = get_track_metadata(filepath, file, stat)
                if not meta:
                    continue
                if known:
                    meta["id"] = known[0]  # Conserva el ID: covers/stream/cola siguen funcionando
                    to_update.append(meta)
                else:
                    to_insert.append(meta)

                if len(to_insert) + len(to_update) >= BATCH_SIZE:
                    flush()
                    print(f"Procesados {progress['processed']} archivos...", flush=True)

        flush()

        # Borrar lo que ya no existe en la ruta actual
        stale_ids = [v[0] for p, v in existing.items() if p not in seen]
        for i in range(0, len(stale_ids), BATCH_SIZE):
            db.execute(delete(Track).where(Track.id.in_(stale_ids[i:i + BATCH_SIZE])))
        db.commit()
        progress["removed"] = len(stale_ids)

        Config.last_status = True
        print(
            f"Escaneo finalizado. Nuevos: {progress['added']}, actualizados: {progress['updated']}, "
            f"eliminados: {progress['removed']}.",
            flush=True,
        )
    except Exception as e:
        print(f"Error general en escaneo: {e}", flush=True)
        db.rollback()
    finally:
        db.close()


def monitor_usb():
    # También dispara el primer escaneo al arrancar (last_status empieza en False)
    while True:
        try:
            current_status = is_dir_available(Config.MUSIC_DIR)
            if current_status and not Config.last_status:
                scan_directory()
            Config.last_status = current_status
        except Exception as e:
            print(f"Error en monitor: {e}", flush=True)
        time.sleep(5)
