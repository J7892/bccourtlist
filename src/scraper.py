"""
Daily scraper & database pipeline for BC Criminal Court Lists.
Features:
- Crawls index pages for:
    * Provincial Daily Lists
    * Supreme Daily Lists
    * Provincial Completed Lists
    * Supreme Completed Lists
    * Provincial Advance Lists
- Concurrent downloading and parsing with a polite thread pool (default: 4 workers).
- Checks for file-level duplicates using SHA256 hashes against `processed_files`.
- Thread-safe batch writes to SQLite database `data/court_data.db`.
- Updates dispositions and results on completed cases.
- Exports gzipped JSON datasets (`data/advanced_lists.json.gz`, `data/daily_court_lists.json.gz`) and monthly historical shards (`data/archive/YYYY-MM.json.gz` + `manifest.json`) for GitHub Pages.
- Compresses SQLite database and bulk CSVs (`*.gz`) for GitHub Release storage.
"""

import io
import os
import re
import csv
import gzip
import json
import time
import shutil
import hashlib
import logging
import urllib.request
from collections import defaultdict
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor, as_completed

from src.db import init_db, get_connection, is_file_already_processed, record_processed_file, purge_expired_advanced_appearances
from src.parser import parse_provincial_daily_or_advance, parse_supreme_daily, parse_completed_list

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

MAX_WORKERS = 4  # Gentle on BC government servers while speeding up execution ~4x

INDEX_CONFIGS = [
    {
        "category": "prov_daily",
        "court_level": "Provincial",
        "index_url": "https://justice.gov.bc.ca/courts/DAPCindex.html",
        "target_table": "appearances",
        "parser": parse_provincial_daily_or_advance,
        "is_completed": False
    },
    {
        "category": "supreme_daily",
        "court_level": "Supreme",
        "index_url": "https://justice.gov.bc.ca/courts/DASCindex.html",
        "target_table": "appearances",
        "parser": parse_supreme_daily,
        "is_completed": False
    },
    {
        "category": "prov_completed",
        "court_level": "Provincial",
        "index_url": "https://justice.gov.bc.ca/courts/DACCPindex.html",
        "target_table": "appearances",
        "parser": lambda data, fn: parse_completed_list(data, fn, court_level="Provincial"),
        "is_completed": True
    },
    {
        "category": "supreme_completed",
        "court_level": "Supreme",
        "index_url": "https://justice.gov.bc.ca/courts/DACCSindex.html",
        "target_table": "appearances",
        "parser": lambda data, fn: parse_completed_list(data, fn, court_level="Supreme"),
        "is_completed": True
    },
    {
        "category": "prov_advance",
        "court_level": "Provincial",
        "index_url": "https://justice.gov.bc.ca/courts/PCDCindex.html",
        "target_table": "advanced_appearances",
        "parser": parse_provincial_daily_or_advance,
        "is_completed": False
    }
]

def fetch_url(url, timeout=25):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()

def get_pdf_links_from_index(index_url):
    html_content = fetch_url(index_url).decode("utf-8", errors="ignore")
    matches = re.findall(r'<a\s+href=[\"\']?([^\"\' >]+\.pdf)[\"\']?', html_content, re.IGNORECASE)
    links = []
    seen = set()
    for m in matches:
        full_url = urljoin(index_url, m.strip())
        fn = m.strip().split('/')[-1]
        if fn not in seen:
            seen.add(fn)
            links.append((fn, full_url))
    return links

def download_and_parse_task(task_info):
    """
    Worker task: downloads a single PDF and parses it in memory.
    Returns: dict with metadata, parsed records, and status.
    """
    category = task_info["category"]
    filename = task_info["filename"]
    file_url = task_info["file_url"]
    parser_fn = task_info["parser"]
    existing_sha_set = task_info["existing_sha_set"]

    try:
        pdf_data = fetch_url(file_url)
        sha256 = hashlib.sha256(pdf_data).hexdigest()

        # Check if already processed in this version
        if (filename, sha256) in existing_sha_set:
            return {
                "status": "skipped",
                "filename": filename,
                "file_url": file_url,
                "category": category,
                "sha256": sha256,
                "records": [],
                "metadata": {}
            }

        metadata, records = parser_fn(pdf_data, filename)
        return {
            "status": "success",
            "filename": filename,
            "file_url": file_url,
            "category": category,
            "sha256": sha256,
            "records": records,
            "metadata": metadata
        }
    except Exception as e:
        return {
            "status": "error",
            "filename": filename,
            "file_url": file_url,
            "category": category,
            "error": str(e)
        }

def save_appearances_to_db(conn, table_name, records, is_completed=False, source_category=""):
    cur = conn.cursor()
    saved = 0
    updated = 0

    if table_name == "appearances":
        for r in records:
            # Match existing appearance on core primary keys (court_level, court_name, court_date, file_number, cnt)
            cur.execute("""
                SELECT id, room, rsn, result, disposition, status FROM appearances
                WHERE court_level = ? AND court_name = ? AND court_date = ? 
                  AND file_number = ? AND cnt = ?
            """, (r['court_level'], r['court_name'], r['court_date'], r['file_number'], r['cnt']))
            existing = cur.fetchone()

            if existing:
                if is_completed or r.get('disposition') or r.get('result'):
                    cur.execute("""
                        UPDATE appearances
                        SET result = COALESCE(NULLIF(?, ''), result),
                            next_appearance = COALESCE(NULLIF(?, ''), next_appearance),
                            disposition = COALESCE(NULLIF(?, ''), disposition),
                            agency_file = COALESCE(NULLIF(?, ''), agency_file),
                            status = CASE WHEN ? != '' THEN 'Completed' ELSE status END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                    """, (
                        r.get('result', ''),
                        r.get('next_appearance', ''),
                        r.get('disposition', ''),
                        r.get('agency_file', ''),
                        r.get('disposition', ''),
                        existing['id']
                    ))
                    updated += 1
            else:
                cur.execute("""
                    INSERT OR IGNORE INTO appearances
                    (court_level, court_name, room, court_date, session_time, item_no, file_number, name,
                     proc, ic, counsel, plea, elec, age, rsn, cnt, charge_description, lesser_included,
                     vc, location_of_offence, agency_file, result, next_appearance, disposition, status,
                     source_category, source_filename)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    r['court_level'], r['court_name'], r['room'], r['court_date'], r['session_time'],
                    r['item_no'], r['file_number'], r['name'], r['proc'], r['ic'], r['counsel'],
                    r['plea'], r['elec'], r['age'], r['rsn'], r['cnt'], r['charge_description'],
                    r['lesser_included'], r['vc'], r['location_of_offence'], r.get('agency_file', ''),
                    r.get('result', ''), r.get('next_appearance', ''), r.get('disposition', ''),
                    r.get('status', 'Scheduled'), source_category, r['source_filename']
                ))
                saved += 1
    elif table_name == "advanced_appearances":
        for r in records:
            cur.execute("""
                INSERT OR REPLACE INTO advanced_appearances
                (court_level, court_name, room, court_date, session_time, item_no, file_number, name,
                 proc, ic, counsel, plea, elec, age, rsn, cnt, charge_description, lesser_included,
                 vc, location_of_offence, source_filename)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                r['court_level'], r['court_name'], r['room'], r['court_date'], r['session_time'],
                r['item_no'], r['file_number'], r['name'], r['proc'], r['ic'], r['counsel'],
                r['plea'], r['elec'], r['age'], r['rsn'], r['cnt'], r['charge_description'],
                r['lesser_included'], r['vc'], r['location_of_offence'], r['source_filename']
            ))
            saved += 1

    return saved, updated

def _write_gzip_bytes(path, raw_bytes):
    """Writes deterministic gzip output (mtime=0) so unchanged shards produce zero git diff."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, compresslevel=6, mtime=0) as gz_f:
            gz_f.write(raw_bytes)


def _write_gzip_json(path, obj):
    payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    _write_gzip_bytes(path, payload)


def _write_gzip_csv(path, rows):
    if not rows:
        return
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    _write_gzip_bytes(path, buf.getvalue().encode("utf-8"))


def _parse_court_date(d_str):
    from datetime import datetime
    if not d_str:
        return None
    try:
        return datetime.strptime(d_str.strip().upper(), "%d-%b-%Y")
    except Exception:
        return None


def _to_compact_archive_row(r):
    return {
        'fn': r['file_number'],
        'nm': r['name'],
        'cd': r['court_date'] or '',
        'cn': r['court_name'],
        'cl': r['court_level'],
        'rm': r['room'] or '',
        'tm': r['session_time'] or '',
        'cnt': r['cnt'] or '',
        'ch': r['charge_description'] or '',
        'rs': r['result'] or '',
        'dp': r['disposition'] or '',
        'st': r['status'] or 'Scheduled',
        'pr': r['proc'] or '',
        'ic': r['ic'] or '',
        'cs': r['counsel'] or '',
        'rsn': r['rsn'] or '',
        'loc': r['location_of_offence'] or '',
        'pl': r['plea'] or '',
        'el': r['elec'] or '',
        'ag': r['age'] or '',
        'vc': r['vc'] or '',
        'li': r['lesser_included'] or '',
        'af': r['agency_file'] or '',
        'na': r['next_appearance'] or ''
    }


def export_data_files(conn, output_dir, days_window=30):
    from datetime import datetime, timedelta
    os.makedirs(output_dir, exist_ok=True)
    cur = conn.cursor()

    # 1. Purge expired dates from advanced_appearances so it stays a 5-day snapshot
    purge_expired_advanced_appearances(conn)

    # 2. Export Advanced appearances (gzipped JSON for frontend + gzipped CSV for release)
    cur.execute("SELECT * FROM advanced_appearances")
    adv_rows = [dict(row) for row in cur.fetchall()]
    adv_rows.sort(key=lambda r: (
        _parse_court_date(r.get('court_date')) or datetime.max,
        r.get('court_name') or '',
        r.get('file_number') or '',
        r.get('cnt') or '',
        r.get('id') or 0
    ))

    adv_json_gz_path = os.path.join(output_dir, "advanced_lists.json.gz")
    _write_gzip_json(adv_json_gz_path, adv_rows)

    adv_csv_gz_path = os.path.join(output_dir, "advanced_lists.csv.gz")
    if adv_rows:
        _write_gzip_csv(adv_csv_gz_path, adv_rows)

    # 3. Export Centralized Appearances sorted chronologically (newest date first)
    cur.execute("SELECT * FROM appearances")
    all_app_rows = [dict(row) for row in cur.fetchall()]
    all_app_rows.sort(key=lambda r: (
        -(_parse_court_date(r.get('court_date')) or datetime.min).toordinal(),
        r.get('court_name') or '',
        r.get('file_number') or '',
        r.get('cnt') or '',
        r.get('id') or 0
    ))

    # Gzipped full CSV for GitHub Release bulk download (ignored by git)
    app_csv_gz_path = os.path.join(output_dir, "daily_court_lists.csv.gz")
    if all_app_rows:
        _write_gzip_csv(app_csv_gz_path, all_app_rows)

    # Rolling 30-day window (gzipped JSON for instant browser startup)
    recent_app_rows = []
    latest_dt = None
    if all_app_rows:
        parsed_dates = [dt for dt in (_parse_court_date(r.get('court_date')) for r in all_app_rows) if dt is not None]
        if parsed_dates:
            latest_dt = max(parsed_dates)
            cutoff_dt = latest_dt - timedelta(days=days_window)
            for r in all_app_rows:
                dt = _parse_court_date(r.get('court_date'))
                if dt is None or dt >= cutoff_dt:
                    recent_app_rows.append(r)
        else:
            recent_app_rows = all_app_rows

    app_json_gz_path = os.path.join(output_dir, "daily_court_lists.json.gz")
    _write_gzip_json(app_json_gz_path, recent_app_rows)

    # 4. Generate Monthly Sharded Historical Archive (data/archive/YYYY-MM.json.gz + manifest.json)
    archive_dir = os.path.join(output_dir, "archive")
    os.makedirs(archive_dir, exist_ok=True)

    shards_by_month = defaultdict(list)
    month_labels = {}
    for r in all_app_rows:
        dt = _parse_court_date(r.get('court_date'))
        if dt is not None:
            month_key = dt.strftime("%Y-%m")
            if month_key not in month_labels:
                month_labels[month_key] = dt.strftime("%b %Y")
        else:
            month_key = "unknown"
            month_labels[month_key] = "Undated"
        shards_by_month[month_key].append(_to_compact_archive_row(r))

    manifest_shards = []
    for month_key in sorted(shards_by_month.keys(), reverse=True):
        rows_for_month = shards_by_month[month_key]
        shard_rel_path = f"data/archive/{month_key}.json.gz"
        shard_abs_path = os.path.join(archive_dir, f"{month_key}.json.gz")
        _write_gzip_json(shard_abs_path, rows_for_month)
        manifest_shards.append({
            "month": month_key,
            "label": month_labels[month_key],
            "file": shard_rel_path,
            "count": len(rows_for_month)
        })

    manifest = {
        "total_records": len(all_app_rows),
        "latest_court_date": latest_dt.strftime("%d-%b-%Y").upper() if latest_dt else "",
        "shards": manifest_shards
    }
    manifest_path = os.path.join(archive_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    logging.info(f"Exported {len(adv_rows)} advanced rows to {adv_json_gz_path}")
    logging.info(f"Exported {len(recent_app_rows)} recent appearances ({days_window}-day window) to {app_json_gz_path}")
    logging.info(f"Exported {len(all_app_rows)} archive rows across {len(manifest_shards)} monthly shards in {archive_dir}")


def compress_db_for_release(db_path):
    """Compresses SQLite database to court_data.db.gz after connection is closed (for GitHub Release storage)."""
    if not os.path.exists(db_path):
        return
    gz_path = db_path + ".gz"
    with open(db_path, "rb") as src_f, open(gz_path, "wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0) as gz_out:
            shutil.copyfileobj(src_f, gz_out, length=1024 * 1024)
    size_mb = os.path.getsize(gz_path) / (1024 * 1024)
    logging.info(f"Compressed SQLite DB for release: {gz_path} ({size_mb:.2f} MB)")



def run_pipeline(limit_per_category=None, max_workers=MAX_WORKERS):
    """
    Executes the ingestion pipeline with parallel downloads and safe single-threaded DB writes.
    """
    start_time = time.time()
    init_db()
    conn = get_connection()
    data_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

    # Load existing (filename, sha256) pairs into memory for instant lookup
    cur = conn.cursor()
    cur.execute("SELECT filename, sha256 FROM processed_files")
    existing_sha_set = {(row['filename'], row['sha256']) for row in cur.fetchall()}

    total_downloaded = 0
    total_skipped = 0
    total_records = 0

    for cfg in INDEX_CONFIGS:
        category = cfg["category"]
        logging.info(f"--- Fetching index for {category} ({cfg['index_url']}) ---")
        try:
            pdf_links = get_pdf_links_from_index(cfg["index_url"])
            logging.info(f"Found {len(pdf_links)} PDF files for {category}")
        except Exception as e:
            logging.error(f"Failed to fetch index for {category}: {e}")
            continue

        if limit_per_category:
            pdf_links = pdf_links[:limit_per_category]

        tasks = []
        for filename, file_url in pdf_links:
            tasks.append({
                "category": category,
                "filename": filename,
                "file_url": file_url,
                "parser": cfg["parser"],
                "existing_sha_set": existing_sha_set
            })

        # Process downloads and parsing concurrently
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_file = {executor.submit(download_and_parse_task, t): t["filename"] for t in tasks}

            for future in as_completed(future_to_file):
                res = future.result()
                status = res["status"]
                filename = res["filename"]

                if status == "skipped":
                    logging.info(f"Skipping unmodified file (duplicate SHA256): {filename}")
                    total_skipped += 1
                elif status == "error":
                    logging.error(f"Error processing {filename}: {res.get('error')}")
                elif status == "success":
                    total_downloaded += 1
                    records = res["records"]
                    metadata = res["metadata"]

                    # Safe single-threaded DB write
                    saved, updated = save_appearances_to_db(
                        conn,
                        cfg["target_table"],
                        records,
                        is_completed=cfg["is_completed"],
                        source_category=category
                    )

                    record_processed_file(
                        conn,
                        category,
                        records[0]['court_name'] if records else filename,
                        filename,
                        res["file_url"],
                        res["sha256"],
                        metadata.get('report_id', ''),
                        metadata.get('report_date', ''),
                        metadata.get('court_date', ''),
                        len(records)
                    )
                    existing_sha_set.add((filename, res["sha256"]))
                    conn.commit()

                    total_records += len(records)
                    logging.info(f"Processed {filename}: {len(records)} records (Saved: {saved}, Updated: {updated})")

    # Export latest dataset for dashboard and compress DB for GitHub Release
    export_data_files(conn, data_dir)
    conn.close()
    compress_db_for_release(os.path.join(data_dir, "court_data.db"))

    elapsed = time.time() - start_time
    logging.info(f"Pipeline complete in {elapsed:.1f}s! Downloaded: {total_downloaded}, Skipped (duplicate): {total_skipped}, Total Records Extracted: {total_records}")

if __name__ == "__main__":
    import sys
    if "--export-only" in sys.argv:
        init_db()
        conn = get_connection()
        data_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        export_data_files(conn, data_dir)
        conn.close()
        compress_db_for_release(os.path.join(data_dir, "court_data.db"))
    else:
        limit = int(sys.argv[1]) if len(sys.argv) > 1 else None
        run_pipeline(limit_per_category=limit)
