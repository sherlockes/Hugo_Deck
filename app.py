import os
import re
import datetime
import subprocess
import shutil
import threading
import time
import socket
from flask import Flask, jsonify, render_template, request, send_from_directory

app = Flask(__name__)
app.config['TEMPLATES_AUTO_RELOAD'] = True

REPO_URL = os.environ.get("REPO_URL", "https://github.com/sherlockes/sherlockes.github.io.git")
REPO_DIR = "/site/repo"

HUGO_PREVIEW_URL = os.environ.get("HUGO_PREVIEW_URL", "").strip()
if not HUGO_PREVIEW_URL:
    for env_path in [".env", "../.env", "/site/.env", "/app/.env"]:
        if os.path.exists(env_path):
            try:
                with open(env_path, "r") as f:
                    for line in f:
                        if line.strip().startswith("HUGO_PREVIEW_URL="):
                            val = line.split("=", 1)[1].strip().replace('"', '').replace("'", "")
                            if val:
                                HUGO_PREVIEW_URL = val
                            break
            except:
                pass
            if HUGO_PREVIEW_URL:
                break

LOGS_BUFFER = []
MAX_LOGS = 300
hugo_proc = None
proc_lock = threading.Lock()

# Keep track of the last known client host IP to use on automatic restarts
last_host_ip = "localhost"

# Combined configuration flag for drafts and future articles
build_drafts_and_future = True

# Global dictionary to store the latest parsed build metrics
build_metrics = {
    "pages": "N/A",
    "static_files": "N/A",
    "build_time": "N/A"
}

# Auto-shutdown on inactivity (15 minutes of no API polling/tab activity)
last_activity_time = time.time()
INACTIVITY_TIMEOUT = 900 # 15 minutes in seconds

def update_activity():
    global last_activity_time
    last_activity_time = time.time()

def inactivity_checker():
    global last_activity_time, hugo_proc
    while True:
        time.sleep(30) # Check every 30 seconds
        if hugo_proc and hugo_proc.poll() is None:
            idle_time = time.time() - last_activity_time
            if idle_time > INACTIVITY_TIMEOUT:
                add_log(f"⏰ Auto-apagado por inactividad ({int(idle_time // 60)} minutos sin recibir peticiones de la pestaña).")
                with proc_lock:
                    stop_hugo_internal()

def get_recent_edited_files():
    """Scans repo content folder for the 3 most recently modified markdown files and generates their Hugo URLs."""
    if not os.path.exists(REPO_DIR):
        return []
    
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return []
    
    files_list = []
    try:
        for root, dirs, files in os.walk(content_dir):
            for file in files:
                if file.endswith(".md"):
                    path = os.path.join(root, file)
                    try:
                        mtime = os.path.getmtime(path)
                        rel_path = os.path.relpath(path, content_dir)
                        files_list.append((rel_path, mtime))
                    except:
                        pass
    except Exception as e:
        return []
                        
    # Sort files by modified time desc
    files_list.sort(key=lambda x: x[1], reverse=True)
    
    recent_files = []
    for rel_path, _ in files_list[:3]:
        # Generate clean URL path: "posts/mi-post.md" -> "/posts/mi-post/"
        clean_path = rel_path.rsplit(".", 1)[0]
        
        # Handle index / _index files
        if clean_path.endswith("/index") or clean_path == "index":
            clean_path = clean_path.rsplit("/index", 1)[0]
        elif clean_path.endswith("/_index") or clean_path == "_index":
            clean_path = clean_path.rsplit("/_index", 1)[0]
            
        if clean_path == "" or clean_path == "index":
            url_path = "/"
        else:
            url_path = f"/{clean_path}/"
            
        # Capitalize and format display name
        display_name = rel_path.split("/")[-1].rsplit(".", 1)[0].replace("-", " ").replace("_", " ").capitalize()
        recent_files.append({
            "name": display_name,
            "url": url_path
        })
    return recent_files

def get_file_from_url_path(url_path):
    """Maps a Hugo URL path back to the actual markdown file in REPO_DIR."""
    import re
    import urllib.parse
    
    # Decode URL-encoded characters (like %C3%B3 to ó)
    url_path = urllib.parse.unquote(url_path)
    
    if not os.path.exists(REPO_DIR):
        return None
        
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return None

    cleaned_path = url_path.strip("/")
    if not cleaned_path:
        return None

    # Use the last component of the path for matching (e.g. /post/emacs-desde-cero/ -> emacs-desde-cero)
    last_segment = cleaned_path.split("/")[-1]

    # Helper to slugify text
    def slugify(text):
        text = text.lower()
        # Simple accent removal
        accents = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u"}
        for k, v in accents.items():
            text = text.replace(k, v)
        text = re.sub(r'[^a-z0-9\s.-]', '', text)
        text = re.sub(r'[\s_]+', '-', text)
        text = re.sub(r'-+', '-', text)
        return text.strip('-')

    target_slug = slugify(last_segment)

    # Walk through the content directory to find a match
    for root, _, files in os.walk(content_dir):
        for file in files:
            if file.endswith((".md", ".html")):
                full_path = os.path.join(root, file)
                
                # Check 1: Filename match (ignoring date prefix and extension)
                base_name = file.rsplit(".", 1)[0]
                # Remove common date formats like YYYYMMDD_ or YYYY-MM-DD-
                clean_base = re.sub(r'^\d{8}_', '', base_name)
                clean_base = re.sub(r'^\d{4}-\d{2}-\d{2}-', '', clean_base)
                if slugify(clean_base) == target_slug:
                    return full_path
                    
                # Check 2: Parse front matter of the file
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        lines = []
                        # Only read first 30 lines (usually contains front matter)
                        for _ in range(30):
                            line = f.readline()
                            if not line:
                                break
                            lines.append(line)
                        
                        front_matter_str = "".join(lines)
                        
                        # Check slug:
                        slug_match = re.search(r'^slug:\s*["\']?([^"\n\']+)["\']?', front_matter_str, re.MULTILINE | re.IGNORECASE)
                        if slug_match and slugify(slug_match.group(1)) == target_slug:
                            return full_path
                            
                        # Check url:
                        url_match = re.search(r'^url:\s*["\']?([^"\n\']+)["\']?', front_matter_str, re.MULTILINE | re.IGNORECASE)
                        if url_match and slugify(url_match.group(1)) == target_slug:
                            return full_path
                            
                        # Check title:
                        title_match = re.search(r'^title:\s*["\']?([^"\n\']+)["\']?', front_matter_str, re.MULTILINE | re.IGNORECASE)
                        if title_match and slugify(title_match.group(1)) == target_slug:
                            return full_path
                except Exception as e:
                    pass

    return None

@app.route("/api/edit-info", methods=["GET"])
def get_edit_info():
    update_activity()
    path = request.args.get("path", "").strip()
    if not path:
        return jsonify({"editable": False, "error": "No path provided"}), 400
        
    file_path = get_file_from_url_path(path)
    if not file_path:
        return jsonify({"editable": False})
        
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        return jsonify({
            "editable": True,
            "file_path": os.path.relpath(file_path, REPO_DIR),
            "content": content
        })
    except Exception as e:
        return jsonify({"editable": False, "error": str(e)}), 500

FRONTMATTER_RE = re.compile(r'^(---\r?\n)(.*?)(\r?\n---(?:\r?\n|$))', re.DOTALL)
FRONTMATTER_DATE_RE = re.compile(r'^(date:[ \t]*)(["\']?)(\d{4}-\d{2}-\d{2})(["\']?)([ \t]*)$', re.MULTILINE)


def _extract_frontmatter_date(content):
    """Returns the YYYY-MM-DD date inside YAML front matter, or None."""
    fm_match = FRONTMATTER_RE.match(content or "")
    if not fm_match:
        return None
    date_match = FRONTMATTER_DATE_RE.search(fm_match.group(2))
    return date_match.group(3) if date_match else None


def _update_markdown_frontmatter_date(rel_file_path, new_content, existing_content):
    """Updates YAML front matter date to today when a Markdown file changes and date wasn't manually edited."""
    if not rel_file_path.lower().endswith(".md") or new_content == existing_content:
        return new_content, False, None

    fm_match = FRONTMATTER_RE.match(new_content)
    if not fm_match:
        return new_content, False, None

    old_date = _extract_frontmatter_date(existing_content)
    date_match = FRONTMATTER_DATE_RE.search(fm_match.group(2))
    if not date_match:
        return new_content, False, None

    current_date = date_match.group(3)
    if old_date is not None and current_date != old_date:
        return new_content, False, None

    today_iso = datetime.date.today().isoformat()
    if current_date == today_iso:
        return new_content, False, None

    fm_body = fm_match.group(2)
    updated_fm_body = (
        fm_body[:date_match.start(3)]
        + today_iso
        + fm_body[date_match.end(3):]
    )
    updated_content = (
        fm_match.group(1)
        + updated_fm_body
        + fm_match.group(3)
        + new_content[fm_match.end():]
    )
    return updated_content, True, today_iso


@app.route("/api/save-file", methods=["POST"])
def save_file():
    update_activity()
    data = request.json or {}
    rel_file_path = data.get("file_path", "").strip()
    content = data.get("content", "")
    
    if not rel_file_path:
        return jsonify({"status": "error", "message": "No file path provided"}), 400
        
    # Ensure it's safe and doesn't escape the REPO_DIR
    full_path = os.path.abspath(os.path.join(REPO_DIR, rel_file_path))
    if not full_path.startswith(os.path.abspath(REPO_DIR)):
        return jsonify({"status": "error", "message": "Access denied"}), 403
        
    if not os.path.exists(full_path):
        return jsonify({"status": "error", "message": "File not found"}), 404
        
    try:
        with open(full_path, "r", encoding="utf-8") as f:
            existing_content = f.read()

        updated_content, date_updated, updated_date = _update_markdown_frontmatter_date(
            rel_file_path, content, existing_content
        )

        with open(full_path, "w", encoding="utf-8") as f:
            f.write(updated_content)
        if date_updated:
            add_log(f"📝 Artículo modificado y guardado en disco: {rel_file_path} (fecha actualizada a {updated_date})")
        else:
            add_log(f"📝 Artículo modificado y guardado en disco: {rel_file_path}")
        return jsonify({
            "status": "success",
            "message": "Artículo guardado con éxito.",
            "content": updated_content,
            "date_updated": date_updated,
            "updated_date": updated_date
        })
    except Exception as e:
        add_log(f"❌ Error al guardar artículo: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/delete-file", methods=["POST"])
def delete_file():
    update_activity()
    data = request.json or {}
    rel_file_path = data.get("file_path", "").strip()

    if not rel_file_path:
        return jsonify({"status": "error", "message": "No se proporcionó la ruta del archivo."}), 400

    full_path = os.path.abspath(os.path.join(REPO_DIR, rel_file_path))
    if not full_path.startswith(os.path.abspath(REPO_DIR)):
        return jsonify({"status": "error", "message": "Acceso denegado."}), 403

    if not os.path.exists(full_path):
        return jsonify({"status": "error", "message": "Archivo no encontrado."}), 404

    try:
        os.remove(full_path)
        add_log(f"🗑️ Artículo eliminado: {rel_file_path}")
        return jsonify({"status": "success", "message": "Artículo eliminado con éxito."})
    except Exception as e:
        add_log(f"❌ Error al eliminar artículo: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/move-file", methods=["POST"])
def move_file():
    update_activity()
    data = request.json or {}
    rel_file_path = data.get("file_path", "").strip()
    destination = data.get("destination", "").strip()

    if not rel_file_path or not destination:
        return jsonify({"status": "error", "message": "Faltan parámetros (file_path o destination)."}), 400

    full_src = os.path.abspath(os.path.join(REPO_DIR, rel_file_path))
    full_dst = os.path.abspath(os.path.join(REPO_DIR, destination))
    repo_abs = os.path.abspath(REPO_DIR)

    if not full_src.startswith(repo_abs) or not full_dst.startswith(repo_abs):
        return jsonify({"status": "error", "message": "Acceso denegado."}), 403

    if not os.path.exists(full_src):
        return jsonify({"status": "error", "message": "Archivo de origen no encontrado."}), 404

    if os.path.exists(full_dst):
        return jsonify({"status": "error", "message": "Ya existe un archivo en la ruta de destino."}), 409

    try:
        os.makedirs(os.path.dirname(full_dst), exist_ok=True)
        shutil.move(full_src, full_dst)
        new_rel_path = os.path.relpath(full_dst, REPO_DIR)
        add_log(f"📦 Artículo movido: {rel_file_path} → {new_rel_path}")
        return jsonify({"status": "success", "message": "Artículo movido con éxito.", "new_path": new_rel_path})
    except Exception as e:
        add_log(f"❌ Error al mover artículo: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/list-dirs", methods=["GET"])
def list_dirs():
    update_activity()
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return jsonify({"name": "content", "path": "content", "children": []})

    SKIP = {'.git', '.github', '__pycache__', 'node_modules', '.cache', '.hugo_build.lock'}

    def build_tree(abs_path, rel_path):
        children = []
        try:
            for entry in sorted(os.listdir(abs_path)):
                if entry.startswith('.') or entry in SKIP:
                    continue
                full = os.path.join(abs_path, entry)
                if os.path.isdir(full):
                    child_rel = f"{rel_path}/{entry}"
                    children.append({
                        "name": entry,
                        "path": child_rel,
                        "children": build_tree(full, child_rel)
                    })
        except PermissionError:
            pass
        return children

    return jsonify({
        "name": "content",
        "path": "content",
        "children": build_tree(content_dir, "content")
    })

@app.route("/api/list-articles", methods=["GET"])
def list_articles():
    update_activity()
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return jsonify([])

    import re as _re

    def slugify_simple(text):
        text = text.lower()
        accents = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u"}
        for k, v in accents.items():
            text = text.replace(k, v)
        text = _re.sub(r'[^a-z0-9\s._-]', '', text)
        text = _re.sub(r'[\s_]+', '-', text)
        text = _re.sub(r'-+', '-', text)
        return text.strip('-')

    articles = []
    for root, _, files in os.walk(content_dir):
        for file in files:
            if not file.endswith(".md"):
                continue
            full_path = os.path.join(root, file)
            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    head = f.read(1200)

                title = file.rsplit(".", 1)[0]
                slug = ""
                url_path = ""

                fm = _re.search(r'^---\s*\n(.*?)\n---', head, _re.DOTALL)
                if fm:
                    for line in fm.group(1).split("\n"):
                        line = line.strip()
                        if line.startswith("title:"):
                            v = line.split(":", 1)[1].strip().strip('"').strip("'")
                            if v:
                                title = v
                        elif line.startswith("slug:"):
                            slug = line.split(":", 1)[1].strip().strip('"').strip("'")
                        elif line.startswith("url:"):
                            url_path = line.split(":", 1)[1].strip().strip('"').strip("'")

                if not url_path:
                    if slug:
                        url_path = f"/{slug}/"
                    else:
                        base = file.rsplit(".", 1)[0]
                        base = _re.sub(r'^\d{8}_', '', base)
                        base = _re.sub(r'^\d{4}-\d{2}-\d{2}-', '', base)
                        url_path = f"/{slugify_simple(base)}/"

                articles.append({
                    "title": title,
                    "file_path": os.path.relpath(full_path, REPO_DIR),
                    "url_path": url_path
                })
            except Exception:
                pass

    articles.sort(key=lambda x: x["title"].lower())
    return jsonify(articles)

@app.route("/api/upload-image", methods=["POST"])
def upload_image():
    update_activity()
    data = request.json or {}
    file_path = data.get("file_path", "").strip()
    image_b64 = data.get("image", "")
    is_clipboard = data.get("is_clipboard", False)
    is_thumbnail = data.get("is_thumbnail", False)
    overwrite_filename = data.get("overwrite_filename", "").strip()
    if isinstance(is_thumbnail, str):
        is_thumbnail = is_thumbnail.lower() in ("true", "1", "yes")
    add_log(f"📸 Procesando subida de imagen (is_thumbnail={is_thumbnail}, overwrite_filename={overwrite_filename})")
    
    if not file_path:
        return jsonify({"status": "error", "message": "Falta la ruta del artículo."}), 400
    if not image_b64:
        return jsonify({"status": "error", "message": "Falta la imagen."}), 400
        
    filename = os.path.basename(file_path)
    content = ""
    full_article_path = os.path.join(REPO_DIR, file_path)
    if os.path.exists(full_article_path):
        try:
            with open(full_article_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            add_log(f"⚠️ Error al leer el artículo para buscar fecha: {e}")
            
    # Parse date from front matter (creation: "YYYY-MM-DD" or date: "YYYY-MM-DD")
    date_str = ""
    slug = ""
    if content:
        import re
        creation_match = re.search(r'^creation:\s*["\']?(\d{4})[-_/]?(\d{2})[-_/]?(\d{2})["\']?', content, re.MULTILINE)
        if creation_match:
            date_str = f"{creation_match.group(1)}{creation_match.group(2)}{creation_match.group(3)}"
        else:
            date_match = re.search(r'^date:\s*["\']?(\d{4})[-_/]?(\d{2})[-_/]?(\d{2})["\']?', content, re.MULTILINE)
            if date_match:
                date_str = f"{date_match.group(1)}{date_match.group(2)}{date_match.group(3)}"

    # Fallback to filename parsing
    import re
    fn_match = re.match(r'^(\d{8})_(.*?)\.md$', filename)
    if fn_match:
        if not date_str:
            date_str = fn_match.group(1)
        slug = fn_match.group(2)
    else:
        if not date_str:
            import datetime
            date_str = datetime.date.today().strftime("%Y%m%d")
        slug = filename.rsplit(".", 1)[0]
        
    # Standardize slug: lowercase, replace hyphens with underscores
    slug = slug.lower().replace("-", "_")
    
    # Save directory: repo/static/images/
    images_dir = os.path.join(REPO_DIR, "static", "images")
    try:
        os.makedirs(images_dir, exist_ok=True)
    except Exception as e:
        add_log(f"❌ Error al crear directorio de imágenes: {e}")
        return jsonify({"status": "error", "message": "No se pudo crear el directorio de imágenes."}), 500
        
    if overwrite_filename:
        num_str = ""
        candidate_name = os.path.basename(overwrite_filename)
        candidate_path = os.path.join(images_dir, candidate_name)
    elif is_thumbnail:
        num_str = "00"
        candidate_name = f"{date_str}_{slug}_00.jpg"
        candidate_path = os.path.join(images_dir, candidate_name)
    else:
        # Find the first free number XX
        num = 1
        while True:
            num_str = f"{num:02d}"
            candidate_name = f"{date_str}_{slug}_{num_str}.jpg"
            candidate_path = os.path.join(images_dir, candidate_name)
            if not os.path.exists(candidate_path):
                break
            num += 1
        
    # Decode Base64 and write image
    import base64
    try:
        header, encoded = image_b64.split(",", 1) if "," in image_b64 else ("", image_b64)
        image_bytes = base64.b64decode(encoded)
        
        with open(candidate_path, "wb") as img_file:
            img_file.write(image_bytes)
            
        if overwrite_filename:
            add_log(f"📸 Sobreescrita imagen existente: {candidate_name} ({'Portapapeles' if is_clipboard else 'Archivo'})")
            return jsonify({
                "status": "success",
                "filename": candidate_name,
                "overwritten": True
            })
        else:
            add_log(f"📸 Guardada nueva imagen: {candidate_name} ({'Portapapeles' if is_clipboard else 'Archivo'})")
            return jsonify({
                "status": "success",
                "num": num_str,
                "filename": candidate_name
            })
    except Exception as e:
        add_log(f"❌ Error al guardar la imagen {candidate_name}: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def get_existing_taxonomies():
    """Walks through the content directory and extracts unique categories and tags."""
    categories = set()
    tags = set()
    
    if not os.path.exists(REPO_DIR):
        return {"categories": [], "tags": []}
        
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return {"categories": [], "tags": []}
        
    import re
    
    for root, _, files in os.walk(content_dir):
        for file in files:
            if file.endswith(".md"):
                full_path = os.path.join(root, file)
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        # Read the front matter (usually first 1500 chars)
                        head = f.read(1500)
                        
                    fm_match = re.search(r'^---\s*\n(.*?)\n---', head, re.DOTALL)
                    if fm_match:
                        yaml_content = fm_match.group(1)
                        lines = yaml_content.split("\n")
                        
                        in_categories = False
                        in_tags = False
                        
                        for line in lines:
                            stripped = line.strip()
                            if not stripped:
                                continue
                                
                            # Check if we transition to a different key
                            if ":" in stripped and not stripped.startswith("-"):
                                in_categories = False
                                in_tags = False
                                
                                key, _, val = stripped.partition(":")
                                key = key.strip().lower()
                                val = val.strip()
                                
                                if key == "categories":
                                    if val:
                                        if val.startswith("[") and val.endswith("]"):
                                            items = [item.strip().strip('"').strip("'") for item in val[1:-1].split(",") if item.strip()]
                                            categories.update(items)
                                        else:
                                            categories.add(val.strip('"').strip("'"))
                                    else:
                                        in_categories = True
                                elif key == "tags":
                                    if val:
                                        if val.startswith("[") and val.endswith("]"):
                                            items = [item.strip().strip('"').strip("'") for item in val[1:-1].split(",") if item.strip()]
                                            tags.update(items)
                                        else:
                                            tags.add(val.strip('"').strip("'"))
                                    else:
                                        in_tags = True
                                        
                            elif stripped.startswith("-") and (in_categories or in_tags):
                                val = stripped[1:].strip().strip('"').strip("'")
                                if val:
                                    if in_categories:
                                        categories.add(val)
                                    elif in_tags:
                                        tags.add(val)
                except Exception:
                    pass
                    
    return {
        "categories": sorted(list(c for c in categories if c)),
        "tags": sorted(list(t for t in tags if t))
    }

@app.route("/api/taxonomies", methods=["GET"])
def get_taxonomies():
    update_activity()
    return jsonify(get_existing_taxonomies())

@app.route("/api/new-draft", methods=["POST"])
def new_draft():
    update_activity()
    data = request.json or {}
    title = data.get("title", "").strip()
    if not title:
        return jsonify({"status": "error", "message": "El título es obligatorio."}), 400
        
    categories = data.get("categories", ["computing"])
    tags = data.get("tags", ["blog"])
    
    # If empty lists are provided, use defaults
    if not categories:
        categories = ["computing"]
    if not tags:
        tags = ["blog"]
        
    import datetime
    import re
    today = datetime.date.today()
    date_str = today.strftime("%Y%m%d")
    iso_date = datetime.datetime.now().astimezone().isoformat()
    
    # Simple slugify helper for filename and URL path
    def slugify_simple(text):
        text = text.lower()
        accents = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u"}
        for k, v in accents.items():
            text = text.replace(k, v)
        text = re.sub(r'[^a-z0-9\s.-]', '', text)
        text = re.sub(r'[\s_]+', '-', text)
        text = re.sub(r'-+', '-', text)
        return text.strip('-')
        
    slug = slugify_simple(title)
    
    # Filename format: YYYYMMDD_slug_with_underscores.md
    filename_slug = slug.replace("-", "_")
    filename = f"{date_str}_{filename_slug}.md"
    
    # Ensure post directory exists
    post_dir = os.path.join(REPO_DIR, "content", "post")
    os.makedirs(post_dir, exist_ok=True)
    
    full_path = os.path.join(post_dir, filename)
    
    # Prevent overwriting if file already exists
    counter = 1
    while os.path.exists(full_path):
        filename = f"{date_str}_{filename_slug}_{counter}.md"
        full_path = os.path.join(post_dir, filename)
        counter += 1
        
    today_iso = today.isoformat()
    thumbnail_path = f"images/{date_str}_{filename_slug}_00.jpg"
    
    categories_yaml = "\n".join([f'- "{cat}"' for cat in categories])
    tags_yaml = "\n".join([f'- "{tag}"' for tag in tags])
    
    # Read custom template if exists, else fallback to default template
    template_path = "new_template.md"
    template_content = ""
    if os.path.exists(template_path):
        try:
            with open(template_path, "r", encoding="utf-8") as f:
                template_content = f.read()
        except Exception as e:
            add_log(f"⚠️ Error al leer new_template.md: {e}")
            
    if template_content:
        default_content = template_content.replace("{title}", title)\
                                          .replace("{date}", today_iso)\
                                          .replace("{creation}", today_iso)\
                                          .replace("{thumbnail}", thumbnail_path)\
                                          .replace("{categories}", categories_yaml)\
                                          .replace("{tags}", tags_yaml)
    else:
        default_content = f"""---
title: "{title}"
date: "{today_iso}"
creation: "{today_iso}"
description: "He creado {title} para compartir mis opiniones y conocimientos."
thumbnail: "{thumbnail_path}"
disable_comments: true
authorbox: false
toc: false
mathjax: false
categories:
{categories_yaml}
tags: 
{tags_yaml}
draft: true
weight: 5
---

Escribe aquí el contenido de tu nuevo artículo...
"""
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(default_content)
            
        add_log(f"🆕 Creado nuevo borrador: {filename}")
        
        # Relative path from REPO_DIR
        rel_path = os.path.relpath(full_path, REPO_DIR)
        
        return jsonify({
            "status": "success",
            "file_path": rel_path,
            "url_path": f"/{slug}/",
            "content": default_content
        })
    except Exception as e:
        add_log(f"❌ Error al crear nuevo borrador: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/drafts", methods=["GET"])
def get_drafts():
    update_activity()
    if not os.path.exists(REPO_DIR):
        return jsonify([])
        
    content_dir = os.path.join(REPO_DIR, "content")
    if not os.path.exists(content_dir):
        return jsonify([])

    import datetime
    import re
    today_str = datetime.date.today().isoformat()
    
    drafts = []
    for root, _, files in os.walk(content_dir):
        for file in files:
            if file.endswith(".md"):
                full_path = os.path.join(root, file)
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        head = f.read(1500)
                    
                    match = re.search(r'^---\s*\n(.*?)\n---', head, re.DOTALL)
                    if match:
                        yaml_content = match.group(1)
                        is_draft = False
                        title = file
                        date_val = ""
                        
                        for line in yaml_content.split("\n"):
                            line = line.strip()
                            if line.startswith("draft:"):
                                val = line.split(":", 1)[1].strip().lower()
                                is_draft = (val == "true")
                            elif line.startswith("title:"):
                                title_val = line.split(":", 1)[1].strip()
                                if title_val.startswith(('"', "'")) and title_val.endswith(('"', "'")):
                                    title_val = title_val[1:-1]
                                title = title_val
                            elif line.startswith("date:"):
                                date_val = line.split(":", 1)[1].strip().replace('"', '').replace("'", "")
                        
                        is_future = False
                        if date_val:
                            date_match = re.match(r'^(\d{4}-\d{2}-\d{2})', date_val)
                            if date_match:
                                file_date = date_match.group(1)
                                if file_date > today_str:
                                    is_future = True
                        
                        if is_draft or is_future:
                            def slugify_py(text):
                                text = text.lower()
                                accents = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u"}
                                for k, v in accents.items():
                                    text = text.replace(k, v)
                                text = re.sub(r'[^a-z0-9\s.-]', '', text)
                                text = re.sub(r'[\s_]+', '-', text)
                                text = re.sub(r'-+', '-', text)
                                return text.strip('-')
                                
                            slug = slugify_py(title)
                            url_path = f"/{slug}/"
                            
                            drafts.append({
                                "title": title,
                                "file_path": os.path.relpath(full_path, REPO_DIR),
                                "url_path": url_path,
                                "is_draft": is_draft,
                                "is_future": is_future,
                                "date": date_val
                            })
                except Exception as e:
                    pass
                    
    drafts.sort(key=lambda x: x.get("date", "") or "", reverse=True)
    return jsonify(drafts)

def add_log(message):
    global LOGS_BUFFER
    timestamp = time.strftime("%H:%M:%S")
    LOGS_BUFFER.append(f"[{timestamp}] {message}")
    if len(LOGS_BUFFER) > MAX_LOGS:
        LOGS_BUFFER.pop(0)

def log_reader(proc):
    global build_metrics
    try:
        for line in iter(proc.stdout.readline, ''):
            if not line:
                break
            line_str = line.strip()
            add_log(line_str)
            
            # Robust parsing of Hugo's build statistics table & build time
            if "Pages" in line_str and "│" in line_str:
                parts = line_str.split("│")
                if len(parts) > 1:
                    build_metrics["pages"] = parts[1].strip()
            elif "Static files" in line_str and "│" in line_str:
                parts = line_str.split("│")
                if len(parts) > 1:
                    build_metrics["static_files"] = parts[1].strip()
            elif "Built in" in line_str:
                build_metrics["build_time"] = line_str.replace("Built in", "").strip()
        proc.stdout.close()
    except Exception as e:
        add_log(f"Error reading logs: {e}")

def run_clone_and_start(host_ip=None):
    global hugo_proc, build_metrics
    with proc_lock:
        if hugo_proc and hugo_proc.poll() is None:
            add_log("Hugo is already running. Stopping it first...")
            stop_hugo_internal()
        
        # Reset metrics on clean start
        build_metrics = {
            "pages": "N/A",
            "static_files": "N/A",
            "build_time": "N/A"
        }
        
        add_log("🧹 Cleaning old repository content (rm -rf)...")
        try:
            # Using standard rm -rf is 100x more robust than shutil.rmtree on read-only git files
            subprocess.run(["rm", "-rf", REPO_DIR], capture_output=True)
            os.makedirs(REPO_DIR, exist_ok=True)
            add_log("Clean completed successfully.")
        except Exception as e:
            add_log(f"Error cleaning repo: {e}")

        add_log(f"📥 Cloning repository from {REPO_URL}...")
        try:
            # Set GIT_TERMINAL_PROMPT=0 to prevent hanging on authentication prompts
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            res = subprocess.run(["git", "clone", REPO_URL, REPO_DIR], capture_output=True, text=True, env=env)
            if res.returncode != 0:
                add_log(f"Git clone failed: {res.stderr.strip() or res.stdout.strip()}")
                return
            add_log("Git clone completed successfully.")
        except Exception as e:
            add_log(f"Git clone error: {e}")
            return

        start_hugo_internal(host_ip)

def start_hugo_internal(host_ip=None):
    global hugo_proc, build_drafts_and_future, last_host_ip, build_metrics
    if not os.path.exists(REPO_DIR):
        add_log("Repo directory does not exist. Please run a full start.")
        return False
    
    if host_ip:
        last_host_ip = host_ip
    else:
        host_ip = last_host_ip
    
    # Reset metrics before starting up
    build_metrics = {
        "pages": "N/A",
        "static_files": "N/A",
        "build_time": "N/A"
    }
    
    base_url = HUGO_PREVIEW_URL if HUGO_PREVIEW_URL else f"http://{host_ip}:1313"
    add_log(f"🚀 Launching Hugo Server (Borradores y Futuros: {'SÍ' if build_drafts_and_future else 'NO'}) on baseURL {base_url}...")
    try:
        cmd = [
            "hugo", "server",
            "--disableFastRender",
            "--bind", "0.0.0.0",
            "--baseURL", base_url,
            "--navigateToChanged",
            "--poll", "700ms"
        ]
        
        # Check if we are running behind a proxy with standard ports (80/443)
        import urllib.parse
        parsed_url = urllib.parse.urlparse(base_url)
        if parsed_url.scheme in ("http", "https"):
            netloc_parts = parsed_url.netloc.split(":")
            has_custom_port = len(netloc_parts) > 1 and netloc_parts[1] not in ("80", "443")
            if not has_custom_port and parsed_url.hostname not in ("localhost", "127.0.0.1", "0.0.0.0"):
                cmd.append("--appendPort=false")
                lr_port = "443" if parsed_url.scheme == "https" else "80"
                cmd.extend(["--liveReloadPort", lr_port])
                add_log(f"Proxy detected. Adding --appendPort=false and --liveReloadPort={lr_port}")

        if build_drafts_and_future:
            cmd.append("--buildDrafts")
            cmd.append("--buildFuture")

        hugo_proc = subprocess.Popen(
            cmd,
            cwd=REPO_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
        threading.Thread(target=log_reader, args=(hugo_proc,), daemon=True).start()
        add_log("Hugo server process started.")
        return True
    except Exception as e:
        add_log(f"Failed to start Hugo: {e}")
        return False

def stop_hugo_internal():
    global hugo_proc, build_metrics
    # Reset metrics on stop
    build_metrics = {
        "pages": "N/A",
        "static_files": "N/A",
        "build_time": "N/A"
    }
    if hugo_proc and hugo_proc.poll() is None:
        add_log("Terminating Hugo process...")
        hugo_proc.terminate()
        try:
            hugo_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            add_log("Force-killing Hugo process...")
            hugo_proc.kill()
        add_log("Hugo process stopped.")
        hugo_proc = None
    else:
        # Fallback to pkill just in case of orphan processes
        subprocess.run(["pkill", "-f", "hugo"], capture_output=True)
        add_log("Stopped any running Hugo instance.")
        hugo_proc = None

import io
import re
from PIL import Image, ImageDraw, ImageFont

def _get_env_setting(key, default=None):
    """Reads a setting from environment variables or /site/.env."""
    val = os.environ.get(key)
    if val:
        return val.strip().strip('"').strip("'")
    dotenv_path = "/site/.env"
    if os.path.exists(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith(f"{key}="):
                        parsed = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                        if parsed:
                            return parsed
                        break
        except Exception:
            pass
    return default

def _load_title_font(size):
    """Loads Lato-Heavy font from mounted fonts directory with safe fallbacks."""
    candidates = [
        "/site/fonts/Lato-Heavy.ttf",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Lato-Heavy.ttf"),
        "/usr/share/fonts/truetype/lato/Lato-Heavy.ttf",
        "/usr/share/fonts/truetype/lato/Lato-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()

def _max_font_for_text(draw, text, max_width, min_size=14, max_size=52):
    """Finds the largest font size that fits text within max_width."""
    lo, hi = min_size, max_size
    best = min_size
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _load_title_font(mid)
        bbox = draw.textbbox((0, 0), text, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best

def _layout_title_lines(draw, title, max_width=284):
    """Lays out the title on 1 or 2 lines (3 only for extreme lengths) at maximum readable size."""
    words = title.strip().split()
    if not words:
        return [], _load_title_font(36)

    s1 = _max_font_for_text(draw, title, max_width, min_size=14, max_size=52)
    if len(words) == 1 or s1 >= 34:
        return [title], _load_title_font(s1)

    best_s2 = 0
    best_lines2 = None
    best_diff = 10**9
    for i in range(1, len(words)):
        l1 = " ".join(words[:i])
        l2 = " ".join(words[i:])
        s = min(
            _max_font_for_text(draw, l1, max_width, min_size=14, max_size=46),
            _max_font_for_text(draw, l2, max_width, min_size=14, max_size=46),
        )
        font = _load_title_font(s)
        w1 = draw.textbbox((0, 0), l1, font=font)[2]
        w2 = draw.textbbox((0, 0), l2, font=font)[2]
        diff = abs(w1 - w2)
        if s > best_s2 or (s == best_s2 and diff < best_diff):
            best_s2 = s
            best_lines2 = [l1, l2]
            best_diff = diff

    if best_s2 >= 22 or len(words) < 5:
        return best_lines2, _load_title_font(best_s2)

    # Fallback to 3 lines only if 2 lines would be smaller than 22px
    best_s3 = best_s2
    best_lines3 = best_lines2
    best_diff3 = 10**9
    for i in range(1, len(words) - 1):
        for j in range(i + 1, len(words)):
            l1 = " ".join(words[:i])
            l2 = " ".join(words[i:j])
            l3 = " ".join(words[j:])
            s = min(
                _max_font_for_text(draw, l1, max_width, min_size=14, max_size=34),
                _max_font_for_text(draw, l2, max_width, min_size=14, max_size=34),
                _max_font_for_text(draw, l3, max_width, min_size=14, max_size=34),
            )
            font = _load_title_font(s)
            widths = [draw.textbbox((0, 0), ln, font=font)[2] for ln in (l1, l2, l3)]
            diff = max(widths) - min(widths)
            if s > best_s3 or (s == best_s3 and diff < best_diff3):
                best_s3 = s
                best_lines3 = [l1, l2, l3]
                best_diff3 = diff
    return best_lines3, _load_title_font(best_s3)

def _measure_title_block(title, canvas_width=300, margin_x=8, top_y=8, line_gap=6):
    """Computes title lines, font, and bottom y coordinate without drawing."""
    tmp = Image.new("RGBA", (canvas_width, canvas_width), (255, 255, 255, 255))
    draw = ImageDraw.Draw(tmp)
    lines, font = _layout_title_lines(draw, title, max_width=canvas_width - 2 * margin_x)
    y = top_y
    for idx, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        h = bbox[3] - bbox[1]
        y += h + (line_gap if idx < len(lines) - 1 else 0)
    return lines, font, y

def _draw_title_block(canvas, lines, font, top_y=8, line_gap=6, color=(56, 65, 74, 255)):
    """Draws centered title lines onto canvas at the top."""
    draw = ImageDraw.Draw(canvas)
    y = top_y
    for idx, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        x = (canvas.width - w) // 2 - bbox[0]
        draw.text((x, y - bbox[1]), line, font=font, fill=color)
        y += h + (line_gap if idx < len(lines) - 1 else 0)

def _extract_and_fit_illustration(gen_img, target_box):
    """Keys out exterior white/off-white margins, crops tightly, and scales to fill target_box."""
    work = gen_img.convert("RGBA")
    w, h = work.size
    px = work.load()

    # Sample perimeter pixels to determine exterior background color
    border_pixels = []
    for x in range(0, w, max(1, w // 40)):
        border_pixels.append(px[x, 0][:3])
        border_pixels.append(px[x, h - 1][:3])
    for y in range(0, h, max(1, h // 40)):
        border_pixels.append(px[0, y][:3])
        border_pixels.append(px[w - 1, y][:3])

    bg_rgb = tuple(sorted(c[i] for c in border_pixels)[len(border_pixels) // 2] for i in range(3))

    if min(bg_rgb) >= 215:
        seeds = []
        step_x = max(1, w // 16)
        step_y = max(1, h // 16)
        for x in range(0, w, step_x):
            seeds.extend([(x, 0), (x, h - 1)])
        for y in range(0, h, step_y):
            seeds.extend([(0, y), (w - 1, y)])
        seeds.extend([(w - 1, 0), (0, h - 1), (w - 1, h - 1)])

        for sx, sy in seeds:
            cur = px[sx, sy]
            if cur[3] == 0:
                continue
            if max(abs(cur[i] - bg_rgb[i]) for i in range(3)) <= 18:
                ImageDraw.floodfill(work, (sx, sy), (255, 255, 255, 0), thresh=22)

    bbox = work.getchannel("A").getbbox()
    if bbox:
        pad = 2
        crop_box = (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(w, bbox[2] + pad),
            min(h, bbox[3] + pad),
        )
        work = work.crop(crop_box)

    x0, y0, x1, y1 = target_box
    avail_w = max(1, x1 - x0)
    avail_h = max(1, y1 - y0)
    cw, ch = work.size
    scale = min(avail_w / cw, avail_h / ch)
    new_w = max(1, int(round(cw * scale)))
    new_h = max(1, int(round(ch * scale)))

    resized = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
    paste_x = x0 + (avail_w - new_w) // 2
    paste_y = y0 + (avail_h - new_h) // 2
    return resized, (paste_x, paste_y)

def slugify_simple(text):
    text = text.lower()
    accents = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n", "ü": "u"}
    for k, v in accents.items():
        text = text.replace(k, v)
    text = re.sub(r'[^a-z0-9\s.-]', '', text)
    text = re.sub(r'[\s_]+', '-', text)
    text = re.sub(r'-+', '-', text)
    return text.strip('-')

def parse_article_meta(file_path):
    title = ""
    tags = []
    date_str = ""
    slug = ""
    
    if not os.path.exists(file_path):
        return None
        
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
            
        # Extract title
        title_match = re.search(r'^title:\s*["\']?([^"\n\']+)["\']?', content, re.MULTILINE | re.IGNORECASE)
        if title_match:
            title = title_match.group(1).strip()
            
        # Extract slug
        slug_match = re.search(r'^slug:\s*["\']?([^"\n\']+)["\']?', content, re.MULTILINE | re.IGNORECASE)
        if slug_match:
            slug = slug_match.group(1).strip()
        else:
            base_name = os.path.basename(file_path).rsplit(".", 1)[0]
            clean_base = re.sub(r'^\d{8}_', '', base_name)
            clean_base = re.sub(r'^\d{4}-\d{2}-\d{2}-', '', clean_base)
            slug = clean_base
            
        # Extract date
        date_match = re.search(r'^date:\s*["\']?([^"\n\'T\s]+)', content, re.MULTILINE | re.IGNORECASE)
        if date_match:
            date_str = date_match.group(1).replace("-", "").strip()
        else:
            fn = os.path.basename(file_path)
            fn_date_match = re.match(r'^(\d{4})-(\d{2})-(\d{2})', fn)
            if fn_date_match:
                date_str = "".join(fn_date_match.groups())
            else:
                import datetime
                date_str = datetime.date.today().strftime("%Y%m%d")
                
        # Extract tags
        tags_section_match = re.search(r'^tags:\s*\n((?:\s*-\s*.*?\n)+)', content, re.MULTILINE | re.IGNORECASE)
        if tags_section_match:
            tags_lines = tags_section_match.group(1).split("\n")
            for line in tags_lines:
                tag_match = re.search(r'-\s*["\']?(.*?)["\']?$', line)
                if tag_match:
                    tags.append(tag_match.group(1).strip())
        else:
            tags_inline_match = re.search(r'^tags:\s*\[(.*?)\]', content, re.MULTILINE | re.IGNORECASE)
            if tags_inline_match:
                tags = [t.strip().strip('"').strip("'") for t in tags_inline_match.group(1).split(",")]
                
    except Exception as e:
        print(f"Error parsing article meta: {e}")
        
    return {
        "title": title,
        "tags": tags,
        "date_str": date_str,
        "slug": slug
    }

@app.route("/api/generate-thumbnail", methods=["POST"])
def generate_thumbnail():
    data = request.json or {}
    file_path = data.get("file_path")
    custom_title = data.get("custom_title", "").strip()
    
    if not file_path:
        return jsonify({"status": "error", "message": "Falta la ruta del archivo."}), 400
        
    full_path = os.path.abspath(os.path.join(REPO_DIR, file_path))
    meta = parse_article_meta(full_path)
    if not meta:
        return jsonify({"status": "error", "message": f"No se pudo leer la metadata del artículo en la ruta: {file_path}"}), 400
        
    api_key = _get_env_setting("OPENROUTER_API_KEY")
    if not api_key:
        return jsonify({
            "status": "error", 
            "message": "Falta la clave API de OpenRouter. Por favor, añádela como OPENROUTER_API_KEY en tu archivo .env y reinicia el servicio."
        }), 400

    model = _get_env_setting("OPENROUTER_IMAGE_MODEL", "google/gemini-2.5-flash-image")
    image_title = custom_title if custom_title else meta["title"]

    # Pre-measure title block so we know the exact remaining area for the illustrations
    title_lines, title_font, title_bottom_y = _measure_title_block(image_title)
    illustration_box = (4, title_bottom_y + 6, 296, 296)
    avail_w = illustration_box[2] - illustration_box[0]
    avail_h = illustration_box[3] - illustration_box[1]
    target_aspect = "4:3" if (avail_w / max(1, avail_h)) >= 1.25 else "1:1"

    # Read the article content snippet
    article_content = ""
    try:
        with open(full_path, "r", encoding="utf-8") as f:
            article_content = f.read()
    except Exception as e:
        add_log(f"⚠️ Error al leer contenido completo para prompt: {e}")

    # Generate optimized illustration-only prompt via Gemini on OpenRouter
    add_log("🧠 Optimizando prompt de ilustraciones para el thumbnail con Gemini...")
    optimized_prompt = ""
    import urllib.request
    import urllib.error
    import json

    custom_text_model = _get_env_setting("OPENROUTER_TEXT_MODEL")
    text_models = [custom_text_model] if custom_text_model else [
        "google/gemini-2.5-flash-lite",
        "google/gemini-3-flash-preview",
        "google/gemini-3.5-flash",
    ]
    llm_headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    system_prompt = (
        "You are an expert graphic designer and illustrator. Read the article title, tags, and content, "
        "and output a single detailed prompt for an image generation model (FLUX/SDXL) to generate ONLY the illustrations "
        "for a tech blog article cover (the title text will be overlaid separately in post-processing).\n"
        "Requirements for the generated image:\n"
        "1. STRICTLY NO TEXT: Never include any text, titles, words, letters, numbers, labels, or typography in the image. "
        "Always end the prompt with: 'no text, no words, no letters, no typography, pure solid white #FFFFFF background'.\n"
        f"2. SUBJECTS & DENSITY: Describe a rich, vibrant, large-scale cluster of 2 to 4 interconnected modern 3D/vector editorial illustrations, "
        f"icons, and concrete objects representing the core story and inspired by the tags ({', '.join(meta['tags'])}). "
        "The illustrations must be LARGE, BOLD, and tightly composed so they fill 85-95% of the entire frame from left edge to right edge and top to bottom — "
        "NO tiny centered icon floating in huge empty white space. Arrange key focal objects across the left, center, and upper-middle, "
        "keeping the bottom-right corner slightly secondary so a foreground mascot later won't hide the main subject.\n"
        "3. PURE WHITE BACKGROUND: Everything must be cleanly isolated on a pure solid white (#FFFFFF) background. "
        "No colored backdrops, no gray studio gradients, no dark rooms, no borders, no frames.\n"
        "4. CRITICAL SAFETY & MODERATION RULE: Never include direct trademarked brand names, company names, or logos "
        "(such as 'Google', 'YouTube', 'Apple', 'Microsoft', 'Linux Mint', 'IKEA', 'Tesla', 'WhatsApp', 'AdGuard', 'Docker', etc.) "
        "in the prompt, as Black Forest Labs moderation will reject trademarked names. Translate every brand or product into generic visual concepts "
        "(e.g., 'red play-button media icon blocked by a blue security shield', 'open silver laptop showing a bright warning triangle connected by a thick black cable to a dark external monitor', "
        "'flat-pack wooden shelf beside a glowing smart LED bulb and compact wireless round switch').\n"
        "Important: Return ONLY the raw prompt text. No introduction, no quotes, no markdown blocks."
    )

    for text_model in text_models:
        try:
            llm_payload = {
                "model": text_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": f"Title: {image_title}\nTags: {', '.join(meta['tags'])}\nContent snippet:\n{article_content[:2000]}"
                    }
                ],
                "temperature": 0.5
            }
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=json.dumps(llm_payload).encode("utf-8"),
                headers=llm_headers,
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=20) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                choices = res_data.get("choices", [])
                if choices:
                    optimized_prompt = choices[0].get("message", {}).get("content", "").strip()
                    if optimized_prompt.startswith('"') and optimized_prompt.endswith('"'):
                        optimized_prompt = optimized_prompt[1:-1].strip()
                    if optimized_prompt:
                        add_log(f"🧠 Prompt optimizado ({text_model}): {optimized_prompt}")
                        break
        except urllib.error.HTTPError as e:
            err_msg = f"HTTP Error {e.code}"
            try:
                err_body = e.read().decode("utf-8", errors="replace")
                err_json = json.loads(err_body)
                if "error" in err_json and isinstance(err_json["error"], dict):
                    err_msg = err_json["error"].get("message", err_msg)
                elif "message" in err_json:
                    err_msg = err_json.get("message", err_msg)
            except Exception:
                pass
            add_log(f"⚠️ Error al llamar a {text_model} ({e.code}): {err_msg}")
        except Exception as e:
            add_log(f"⚠️ Error al llamar a {text_model} para optimizar el prompt: {e}")

    if not optimized_prompt:
        # Fallback if all LLM calls fail (keep generic to avoid moderation blocks)
        blocked_brands = {"google drive", "google", "youtube", "apple", "microsoft", "amazon", "facebook", "meta", "ikea", "tesla", "whatsapp"}
        clean_tags = [t for t in meta["tags"] if t.lower() not in blocked_brands]
        tags_str = ", ".join(clean_tags) if clean_tags else "modern technology and software tools"
        optimized_prompt = (
            f"A large, vibrant, tightly composed cluster of modern 3D and vector editorial tech illustrations representing {tags_str}, "
            "filling almost the entire frame edge-to-edge with bold colorful objects arranged across the left and center, "
            "cleanly isolated on a pure solid white #FFFFFF background, no gray backdrop, no borders, no text, no words, no letters, no typography."
        )

    payload = {
        "model": model,
        "prompt": optimized_prompt,
        "aspect_ratio": target_aspect,
        "n": 1
    }

    def _call_openrouter_image(req_payload):
        req_obj = urllib.request.Request(
            "https://openrouter.ai/api/v1/images",
            data=json.dumps(req_payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            },
            method="POST"
        )
        with urllib.request.urlopen(req_obj, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))

    add_log(f"🎨 Llamando a OpenRouter ({model}, {target_aspect}) para generar ilustraciones...")
    try:
        try:
            res_data = _call_openrouter_image(payload)
        except urllib.error.HTTPError as aspect_err:
            err_preview = ""
            try:
                err_preview = aspect_err.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if target_aspect != "1:1" and "aspect" in err_preview.lower():
                add_log("⚠️ El modelo no aceptó aspect_ratio 4:3; reintentando con 1:1...")
                payload["aspect_ratio"] = "1:1"
                res_data = _call_openrouter_image(payload)
            else:
                raise urllib.error.HTTPError(
                    aspect_err.url,
                    aspect_err.code,
                    err_preview or aspect_err.reason,
                    aspect_err.headers,
                    io.BytesIO(err_preview.encode("utf-8")) if err_preview else None,
                )

        img_data = res_data.get("data", [])
        if not img_data:
            add_log(f"❌ Respuesta API de OpenRouter vacía: {res_data}")
            return jsonify({"status": "error", "message": "No se recibieron datos de imagen en la respuesta de OpenRouter."}), 500

        first_img = img_data[0]
        img_url = first_img.get("url")
        img_b64 = first_img.get("b64_json")

        img_bytes = None
        if img_b64:
            import base64
            img_bytes = base64.b64decode(img_b64)
        elif img_url:
            with urllib.request.urlopen(img_url, timeout=30) as img_res:
                img_bytes = img_res.read()

        if not img_bytes:
            return jsonify({"status": "error", "message": "No se pudo descargar o decodificar la imagen generada."}), 500

        raw_img = Image.open(io.BytesIO(img_bytes))
        canvas = Image.new("RGBA", (300, 300), (255, 255, 255, 255))
        fitted_art, paste_pos = _extract_and_fit_illustration(raw_img, illustration_box)
        canvas.alpha_composite(fitted_art, dest=paste_pos)
        _draw_title_block(canvas, title_lines, title_font)
        gen_img = canvas

        overlay_path = "/site/thumbnail_overlay.png"
        if not os.path.exists(overlay_path):
            overlay_path = os.path.join(REPO_DIR, "thumbnail_overlay.png")
            
        if os.path.exists(overlay_path):
            try:
                overlay_img = Image.open(overlay_path).convert("RGBA")
                if overlay_img.size != (300, 300):
                    overlay_img = overlay_img.resize((300, 300), Image.Resampling.LANCZOS)
                
                # If the overlay is fully opaque, key out the white background
                alphas = [p[3] for p in overlay_img.getdata()]
                if not alphas or min(alphas) == 255:
                    datas = overlay_img.getdata()
                    newData = []
                    for item in datas:
                        # If it is white or close to white, make it transparent
                        if item[0] > 250 and item[1] > 250 and item[2] > 250:
                            newData.append((255, 255, 255, 0))
                        else:
                            newData.append(item)
                    overlay_img.putdata(newData)
                    add_log("📸 Se detectó plantilla opaca; se convirtió el fondo blanco a transparente.")
                
                gen_img = Image.alpha_composite(gen_img, overlay_img)
                add_log("📸 Se aplicó la plantilla superpuesta (thumbnail_overlay.png)")
            except Exception as ov_err:
                add_log(f"⚠️ Error al aplicar superposición de plantilla: {ov_err}")
        else:
            add_log("⚠️ No se encontró la plantilla 'thumbnail_overlay.png' en la raíz. Generando imagen sin plantilla.")
                 
        target_dir = os.path.join(REPO_DIR, "static", "images")
        os.makedirs(target_dir, exist_ok=True)
        
        # Try to find the exact filename from the article's front matter
        thumbnail_match = re.search(r'^thumbnail:\s*["\']?(?:images/)?([^"\n\']+)["\']?', article_content, re.MULTILINE | re.IGNORECASE)
        if thumbnail_match:
            filename = thumbnail_match.group(1).strip()
        else:
            # Fallback: keep underscores of the slug
            base_name = os.path.basename(file_path).rsplit(".", 1)[0]
            clean_base = re.sub(r'^\d{8}_', '', base_name)
            clean_base = re.sub(r'^\d{4}-\d{2}-\d{2}-', '', clean_base)
            filename = f"{meta['date_str']}_{clean_base}_00.jpg"
            
        target_path = os.path.join(target_dir, filename)
        
        rgb_img = gen_img.convert("RGB")
        rgb_img.save(target_path, "JPEG", quality=90)
        
        add_log(f"🎉 Portada thumbnail generada y guardada con éxito en: static/images/{filename}")
        
        return jsonify({
            "status": "success",
            "filename": filename,
            "web_url": f"/static/images/{filename}"
        })
        
    except urllib.error.HTTPError as e:
        err_msg = f"HTTP Error {e.code}"
        try:
            err_body = e.read().decode("utf-8", errors="replace")
            err_json = json.loads(err_body)
            if "error" in err_json and isinstance(err_json["error"], dict):
                err_msg = err_json["error"].get("message", err_msg)
            elif "message" in err_json:
                err_msg = err_json.get("message", err_msg)
            elif err_body:
                err_msg = f"{err_msg}: {err_body[:200]}"
        except Exception:
            pass
        add_log(f"❌ Error al generar thumbnail ({e.code}): {err_msg}")
        return jsonify({"status": "error", "message": err_msg}), e.code
    except Exception as e:
        add_log(f"❌ Error al generar thumbnail: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/static/images/<path:filename>")
def serve_repo_static_images(filename):
    return send_from_directory(os.path.join(REPO_DIR, "static", "images"), filename)

@app.route("/images/<path:filename>")
def serve_repo_images(filename):
    return send_from_directory(os.path.join(REPO_DIR, "static", "images"), filename)

@app.route("/")
def index():
    update_activity()
    return render_template("index.html")

@app.route("/api/config", methods=["GET", "POST"])
def config():
    global build_drafts_and_future, last_host_ip
    update_activity()
    if request.method == "POST":
        data = request.json or {}
        build_drafts_and_future = data.get("build_drafts_and_future", build_drafts_and_future)
        
        # Keep track of client host
        host = request.headers.get("Host", last_host_ip)
        last_host_ip = host.split(":")[0] if ":" in host else host
        
        add_log(f"🔧 Configuración actualizada: Borradores y Futuros={build_drafts_and_future}")
        return jsonify({"status": "success", "build_drafts_and_future": build_drafts_and_future})

    # Check for GITHUB_TOKEN in env or .env file
    has_token = False
    if os.environ.get("GITHUB_TOKEN", "").strip():
        has_token = True
    else:
        for env_path in [".env", "../.env", "/app/.env"]:
            if os.path.exists(env_path):
                try:
                    with open(env_path, "r") as f:
                        for line in f:
                            if line.strip().startswith("GITHUB_TOKEN="):
                                val = line.split("=", 1)[1].strip().replace('"', '').replace("'", "")
                                if val:
                                    has_token = True
                                break
                except:
                    pass
            if has_token:
                break

    return jsonify({
        "build_drafts_and_future": build_drafts_and_future, 
        "repo_url": REPO_URL,
        "github_token_configured": has_token,
        "hugo_preview_url": HUGO_PREVIEW_URL
    })

@app.route("/api/status")
def status():
    update_activity()
    is_running = hugo_proc is not None and hugo_proc.poll() is None
    port_open = False
    
    # Also verify if the port 1313 is open
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", 1313))
        port_open = True
    except:
        pass
    finally:
        s.close()
        
    return jsonify({
        "running": is_running or port_open,
        "pid": hugo_proc.pid if hugo_proc and hugo_proc.poll() is None else None,
        "metrics": build_metrics,
        "recent_files": get_recent_edited_files()
    })

@app.route("/api/start", methods=["POST"])
def start():
    update_activity()
    host = request.headers.get("Host", last_host_ip)
    ip_or_domain = host.split(":")[0] if ":" in host else host
    threading.Thread(target=run_clone_and_start, args=(ip_or_domain,), daemon=True).start()
    return jsonify({"status": "starting"})

@app.route("/api/restart", methods=["POST"])
def restart():
    update_activity()
    host = request.headers.get("Host", last_host_ip)
    ip_or_domain = host.split(":")[0] if ":" in host else host
    def do_restart():
        with proc_lock:
            stop_hugo_internal()
            time.sleep(1)
            start_hugo_internal(ip_or_domain)
    threading.Thread(target=do_restart, daemon=True).start()
    return jsonify({"status": "restarting"})

@app.route("/api/stop", methods=["POST"])
def stop():
    update_activity()
    with proc_lock:
        stop_hugo_internal()
    return jsonify({"status": "stopped"})

@app.route("/api/logs")
def get_logs():
    update_activity()
    return jsonify({"logs": LOGS_BUFFER})

def save_token_to_env(token):
    if not token:
        return
    env_path = ".env"
    lines = []
    found = False
    
    if os.path.exists(env_path):
        try:
            with open(env_path, "r") as f:
                lines = f.readlines()
            
            for i, line in enumerate(lines):
                if line.strip().startswith("GITHUB_TOKEN="):
                    lines[i] = f"GITHUB_TOKEN={token}\n"
                    found = True
                    break
        except Exception as e:
            add_log(f"⚠️ Error al leer .env para guardar token: {e}")
            
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines.append("\n")
        lines.append(f"GITHUB_TOKEN={token}\n")
        
    try:
        with open(env_path, "w") as f:
            f.writelines(lines)
        add_log("💾 Token de GitHub guardado con éxito en el archivo .env.")
    except Exception as e:
        add_log(f"❌ Error al escribir token en .env: {e}")

@app.route("/api/push", methods=["POST"])
def git_push():
    update_activity()
    data = request.json or {}
    commit_msg = data.get("message", "").strip()
    token = data.get("token", "").strip()
    
    if token:
        save_token_to_env(token)
        os.environ["GITHUB_TOKEN"] = token
    
    if not token:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        for env_path in [".env", "../.env", "/app/.env"]:
            if os.path.exists(env_path):
                try:
                    with open(env_path, "r") as f:
                        for line in f:
                            if line.strip().startswith("GITHUB_TOKEN="):
                                token = line.split("=", 1)[1].strip().replace('"', '').replace("'", "")
                                break
                except:
                    pass
            if token:
                break
    
    if not commit_msg:
        commit_msg = f"Actualización desde Hugo Deck: {time.strftime('%Y-%m-%d %H:%M:%S')}"
        
    if not os.path.exists(REPO_DIR):
        add_log("git-push: El repositorio no existe. Primero clónalo.")
        return jsonify({"status": "error", "message": "El repositorio no existe. Primero clónalo."}), 400
        
    try:
        # Configure local git user/email if not set, to avoid commits failing
        subprocess.run(["git", "config", "user.name", "Hugo Deck"], cwd=REPO_DIR)
        subprocess.run(["git", "config", "user.email", "hugo-deck@local"], cwd=REPO_DIR)
        
        # Check if there are changes to push
        status_res = subprocess.run(["git", "status", "--porcelain"], cwd=REPO_DIR, capture_output=True, text=True)
        if not status_res.stdout.strip():
            add_log("git-push: No hay cambios pendientes para subir.")
            return jsonify({"status": "warning", "message": "No hay cambios pendientes de subir."})
            
        add_log("git-push: Añadiendo archivos modificados/nuevos...")
        subprocess.run(["git", "add", "."], cwd=REPO_DIR)
        
        add_log(f"git-push: Creando commit con mensaje: '{commit_msg}'...")
        commit_res = subprocess.run(["git", "commit", "-m", commit_msg], cwd=REPO_DIR, capture_output=True, text=True)
        add_log(f"git-push: {commit_res.stdout.strip()}")
        
        add_log("git-push: Subiendo cambios a GitHub...")
        
        # Determine push URL
        push_url = "origin"
        if token:
            remote_res = subprocess.run(["git", "remote", "get-url", "origin"], cwd=REPO_DIR, capture_output=True, text=True)
            orig_url = remote_res.stdout.strip()
            if orig_url.startswith("https://"):
                clean_url = orig_url.replace("https://", "")
                if "@" in clean_url:
                    clean_url = clean_url.split("@", 1)[1]
                push_url = f"https://{token}@{clean_url}"
        
        # Get active branch name
        branch_res = subprocess.run(["git", "branch", "--show-current"], cwd=REPO_DIR, capture_output=True, text=True)
        branch = branch_res.stdout.strip() or "main"
        
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        push_res = subprocess.run(["git", "push", push_url, branch], cwd=REPO_DIR, capture_output=True, text=True, env=env)
        
        if push_res.returncode == 0:
            add_log("🎉 Git Push completado con éxito.")
            return jsonify({"status": "success", "message": "¡Cambios subidos a GitHub con éxito!"})
        else:
            err_msg = push_res.stderr.strip() or push_res.stdout.strip()
            add_log(f"❌ Error al hacer Git Push: {err_msg}")
            if any(phrase in err_msg for phrase in ["Authentication failed", "could not read Username", "could not read Password", "terminal prompts disabled"]):
                return jsonify({
                    "status": "error", 
                    "message": "Error de autenticación. Por favor, introduce un Token de Acceso Personal (PAT) válido de GitHub."
                }), 401
            return jsonify({"status": "error", "message": f"Error en Git Push: {err_msg}"}), 500
            
    except Exception as e:
        add_log(f"❌ Excepción durante Git Push: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

# --- Mastodon RSS Auto-Publisher ---

import hashlib
import html
import json
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_MASTODON_RSS_URL = "https://sherblog.es/index.xml"
DEFAULT_MASTODON_INSTANCE = "https://mas.to"
DEFAULT_MASTODON_POLL_INTERVAL = 3600
MASTODON_MAX_STATUS_CHARS = 500
mastodon_lock = threading.Lock()


def _get_mastodon_state_path():
    """Returns the persistent path for storing published Mastodon RSS item IDs."""
    site_data = "/site/data"
    if os.path.isdir(site_data):
        return os.path.join(site_data, "mastodon_state.json")
    local_data = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    os.makedirs(local_data, exist_ok=True)
    return os.path.join(local_data, "mastodon_state.json")


def _get_mastodon_poll_interval():
    """Reads MASTODON_POLL_INTERVAL in seconds from env/.env (min 60s)."""
    raw = _get_env_setting("MASTODON_POLL_INTERVAL", str(DEFAULT_MASTODON_POLL_INTERVAL))
    try:
        return max(60, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MASTODON_POLL_INTERVAL


def _clean_rss_html(raw_html):
    """Converts HTML description content from RSS into clean single-line plain text."""
    if not raw_html:
        return ""
    text = html.unescape(raw_html)
    text = re.sub(r"<(?:br\s*/?|/p|/div|/li)>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _fetch_rss_items(rss_url, timeout=20):
    """Fetches and parses RSS 2.0 (or Atom) items from the given feed URL."""
    req = urllib.request.Request(
        rss_url,
        headers={"User-Agent": "HugoDeck-Mastodon-RSS/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    items = []

    # RSS 2.0: <rss><channel><item>...
    rss_items = root.findall("./channel/item")
    if rss_items:
        for item in rss_items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or link).strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            description = _clean_rss_html(item.findtext("description") or "")
            item_id = guid or link
            if not item_id:
                continue
            items.append({
                "id": item_id,
                "title": title,
                "description": description,
                "link": link or item_id,
                "pub_date": pub_date
            })
        return items

    # Atom fallback: <feed><entry>...
    atom_ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.findall(f"./{atom_ns}entry") or root.findall("./entry"):
        title = (entry.findtext(f"{atom_ns}title") or entry.findtext("title") or "").strip()
        link = ""
        for link_el in entry.findall(f"{atom_ns}link") or entry.findall("link"):
            rel = link_el.attrib.get("rel", "alternate")
            href = (link_el.attrib.get("href") or "").strip()
            if href and (rel == "alternate" or not link):
                link = href
        guid = (entry.findtext(f"{atom_ns}id") or entry.findtext("id") or link).strip()
        summary = (
            entry.findtext(f"{atom_ns}summary")
            or entry.findtext("summary")
            or entry.findtext(f"{atom_ns}content")
            or entry.findtext("content")
            or ""
        )
        pub_date = (entry.findtext(f"{atom_ns}updated") or entry.findtext("updated") or "").strip()
        item_id = guid or link
        if not item_id:
            continue
        items.append({
            "id": item_id,
            "title": title,
            "description": _clean_rss_html(summary),
            "link": link or item_id,
            "pub_date": pub_date
        })
    return items


MASTODON_STATUS_INTRO = "En esto he estado trabajando hoy"


def _format_mastodon_status(link, intro=MASTODON_STATUS_INTRO, max_chars=MASTODON_MAX_STATUS_CHARS):
    """Formats a toot with a fixed intro message and the article link within Mastodon's limit."""
    intro = (intro or "").strip()
    link = (link or "").strip()

    parts = [p for p in (intro, link) if p]
    status = "\n\n".join(parts)
    if len(status) <= max_chars:
        return status

    if link and len(link) < max_chars:
        avail_intro = max_chars - len(link) - 2
        if avail_intro > 1:
            return f"{intro[:avail_intro - 1].rstrip()}…\n\n{link}"
        return link
    return status[:max_chars - 1] + "…"


def _load_mastodon_state():
    """Loads persisted Mastodon RSS tracking state."""
    path = _get_mastodon_state_path()
    default_state = {
        "initialized": False,
        "seen_ids": [],
        "published": [],
        "last_check": None
    }
    if not os.path.exists(path):
        return default_state
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_state
        return {
            "initialized": bool(data.get("initialized", False)),
            "seen_ids": list(data.get("seen_ids", [])),
            "published": list(data.get("published", [])),
            "last_check": data.get("last_check")
        }
    except Exception:
        return default_state


def _save_mastodon_state(state):
    """Atomically writes Mastodon RSS tracking state to disk."""
    path = _get_mastodon_state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Keep bounded history while preserving order
    state["seen_ids"] = state.get("seen_ids", [])[-200:]
    state["published"] = state.get("published", [])[-50:]
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _post_to_mastodon(instance, token, status_text, item_id):
    """Publishes a public status to Mastodon API v1 with an idempotency key."""
    base_url = instance.rstrip("/")
    if not base_url.startswith("http://") and not base_url.startswith("https://"):
        base_url = f"https://{base_url}"
    api_url = f"{base_url}/api/v1/statuses"

    payload = json.dumps({
        "status": status_text,
        "visibility": "public"
    }).encode("utf-8")
    idem_key = hashlib.sha256(item_id.encode("utf-8")).hexdigest()

    req = urllib.request.Request(
        api_url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "HugoDeck-Mastodon-RSS/1.0",
            "Idempotency-Key": idem_key
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_rss_and_publish_mastodon():
    """Checks the configured RSS feed and publishes any new posts to Mastodon."""
    with mastodon_lock:
        rss_url = _get_env_setting("MASTODON_RSS_URL", DEFAULT_MASTODON_RSS_URL)
        instance = _get_env_setting("MASTODON_INSTANCE", DEFAULT_MASTODON_INSTANCE)
        token = _get_env_setting("MASTODON_ACCESS_TOKEN", "")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        try:
            items = _fetch_rss_items(rss_url)
        except Exception as e:
            add_log(f"⚠️ Mastodon RSS: error al leer {rss_url}: {e}")
            return {"status": "error", "message": f"Error al leer el feed RSS: {e}"}

        if not items:
            add_log(f"⚠️ Mastodon RSS: el feed {rss_url} no devolvió artículos.")
            return {"status": "warning", "message": "Feed RSS vacío"}

        state = _load_mastodon_state()

        # First run: seed existing feed entries so historical posts are not re-published
        if not state["initialized"]:
            state["initialized"] = True
            state["seen_ids"] = [item["id"] for item in reversed(items)]
            state["last_check"] = now_iso
            _save_mastodon_state(state)
            add_log(f"🐘 Mastodon RSS inicializado con {len(items)} artículos existentes (sin republicar).")
            if not token:
                add_log("ℹ️ Mastodon: añade MASTODON_ACCESS_TOKEN en .env para activar la publicación automática.")
            return {
                "status": "initialized",
                "seeded_count": len(items),
                "published_count": 0
            }

        seen_set = set(state["seen_ids"])
        new_items = [item for item in items if item["id"] not in seen_set]

        if not new_items:
            state["last_check"] = now_iso
            _save_mastodon_state(state)
            return {
                "status": "ok",
                "new_count": 0,
                "published_count": 0
            }

        if not token:
            add_log(
                f"⚠️ Mastodon: detectados {len(new_items)} artículo(s) nuevo(s) en el RSS, "
                "pero falta MASTODON_ACCESS_TOKEN en .env."
            )
            state["last_check"] = now_iso
            _save_mastodon_state(state)
            return {
                "status": "warning",
                "message": "Falta MASTODON_ACCESS_TOKEN en .env",
                "pending_count": len(new_items),
                "published_count": 0
            }

        published_results = []
        errors = []
        # Publish oldest unseen item first
        for item in reversed(new_items):
            status_text = _format_mastodon_status(item["link"])
            try:
                res_data = _post_to_mastodon(instance, token, status_text, item["id"])
                toot_url = res_data.get("url") or ""
                state["seen_ids"].append(item["id"])
                state["published"].append({
                    "id": item["id"],
                    "title": item["title"],
                    "link": item["link"],
                    "toot_url": toot_url,
                    "published_at": now_iso
                })
                state["last_check"] = now_iso
                _save_mastodon_state(state)
                published_results.append({
                    "title": item["title"],
                    "link": item["link"],
                    "toot_url": toot_url
                })
                add_log(f"🐘 Publicado en Mastodon: {item['title']} → {toot_url or item['link']}")
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                err_msg = f"HTTP {e.code}: {err_body or e.reason}"
                errors.append(f"{item['title']}: {err_msg}")
                add_log(f"❌ Error al publicar en Mastodon ({item['title']}): {err_msg}")
            except Exception as e:
                errors.append(f"{item['title']}: {e}")
                add_log(f"❌ Error al publicar en Mastodon ({item['title']}): {e}")

        state["last_check"] = now_iso
        _save_mastodon_state(state)

        return {
            "status": "error" if errors and not published_results else "ok",
            "new_count": len(new_items),
            "published_count": len(published_results),
            "published": published_results,
            "errors": errors
        }


def mastodon_rss_checker():
    """Background loop that checks the RSS feed at the configured interval."""
    time.sleep(5)
    while True:
        try:
            check_rss_and_publish_mastodon()
        except Exception as e:
            add_log(f"❌ Excepción inesperada en el monitor RSS de Mastodon: {e}")
        interval = _get_mastodon_poll_interval()
        time.sleep(interval)


@app.route("/api/mastodon/status", methods=["GET"])
def mastodon_status():
    update_activity()
    state = _load_mastodon_state()
    return jsonify({
        "token_configured": bool(_get_env_setting("MASTODON_ACCESS_TOKEN", "")),
        "instance": _get_env_setting("MASTODON_INSTANCE", DEFAULT_MASTODON_INSTANCE),
        "rss_url": _get_env_setting("MASTODON_RSS_URL", DEFAULT_MASTODON_RSS_URL),
        "poll_interval_seconds": _get_mastodon_poll_interval(),
        "initialized": state["initialized"],
        "seen_count": len(state["seen_ids"]),
        "last_check": state["last_check"],
        "recent_published": state["published"][-5:]
    })


@app.route("/api/mastodon/check", methods=["POST"])
def mastodon_manual_check():
    update_activity()
    result = check_rss_and_publish_mastodon()
    return jsonify(result)


if __name__ == "__main__":
    # Start background inactivity checker
    threading.Thread(target=inactivity_checker, daemon=True).start()
    # Start background Mastodon RSS auto-publisher
    threading.Thread(target=mastodon_rss_checker, daemon=True).start()
    
    # Automatically start Hugo on startup if repo exists
    if os.path.exists(os.path.join(REPO_DIR, "config.toml")) or os.path.exists(os.path.join(REPO_DIR, "hugo.toml")) or os.path.exists(os.path.join(REPO_DIR, "config.yaml")):
        add_log("Repo found. Starting Hugo server automatically...")
        start_hugo_internal()
    else:
        add_log("No active repository found. Please click 'Clone & Start' to clone and run.")
        
    app.run(host="0.0.0.0", port=1314)
