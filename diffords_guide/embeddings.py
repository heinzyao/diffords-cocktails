"""風味語意檢索：把 review 文字轉成向量，用 cosine 相似度排序。

為什麼是 review 而不是 description
----------------------------------
`description` 是機器模板（「Discover how to make X using A, B, C in N easy
steps」），嵌入它等於嵌入食材欄位，做語意檢索只會拿到「食材相似」的結果 ——
那用 `WHERE item_generic IN (...)` 就夠了。`review` 才是真正的風味描述，
例如 Paper Plane 的「Bittersweet with underlying bourbon character and
lemon zest」。

為什麼不用向量資料庫
------------------
6,961 筆 × 256 維 float32 = 約 7 MB，全部讀進記憶體做矩陣乘法不到 10 毫秒。
FAISS / pgvector 要解決的是這個規模的一千倍以上的問題。
# ponytail: 暴力全表掃描，資料量大一個數量級再考慮近似最近鄰

維度選擇
-------
gemini-embedding-001 預設 3072 維，但支援 Matryoshka 截斷。用 256 維是為了
DB 大小：3072 維會讓 diffords.db 從 8.8 MB 漲到 90 MB 以上，而 bot 每次
cold start 都要從 GCS 下載整顆。

**截斷後的向量不是單位長度**（實測 L2 範數約 0.42），所以存進去之前一律
正規化，檢索時才能直接用點積當 cosine 相似度。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

EMBED_MODEL = "gemini-embedding-001"
DIMS = 256
# Gemini 對單次 embed_content 的 contents 數量有上限，100 是保守值
BATCH_SIZE = 100
# 配額是**按每筆 content** 計算而非每次呼叫（實測 3,000/分鐘），
# 所以一批 100 筆就吃掉 100 個額度 —— 每批之間至少要隔 2 秒才不會撞上。
_BATCH_INTERVAL_SEC = 2.5
# 429 的 RetryInfo 通常建議 ~20 秒
_RETRY_DELAY_SEC = 21
_MAX_RETRIES = 4
# Gemini API 拒絕小於 10 秒的 deadline（400 INVALID_ARGUMENT）
_MIN_TIMEOUT_MS = 10_000
DEFAULT_QUERY_TIMEOUT_MS = 10_000
DEFAULT_INDEX_TIMEOUT_MS = 60_000

# 記憶體索引快取：bot 為 --workers 1、多執行緒架構；以 (abspath, mtime_ns, size)
# 為鍵，GCS 重新下載或 build_index 更新 DB 時會自動失效，避免每次查詢重讀 7 MB BLOB。
_index_cache_lock = threading.Lock()
_index_cache: dict[str, tuple[tuple[int, int, int, int], list[int], np.ndarray]] = {}

_DDL = """
CREATE TABLE IF NOT EXISTS cocktail_embeddings (
    cocktail_id INTEGER PRIMARY KEY REFERENCES cocktails(id) ON DELETE CASCADE,
    vector      BLOB NOT NULL,
    dims        INTEGER NOT NULL,
    source_hash TEXT NOT NULL,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def _source_hash(text: str) -> str:
    """review 文字的指紋，用來判斷重爬後是否需要重新生成向量。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize(vector: list[float]) -> np.ndarray:
    """轉成單位向量，讓之後的點積直接等於 cosine 相似度。"""
    arr = np.asarray(vector, dtype=np.float32)
    if not np.all(np.isfinite(arr)):
        raise ValueError("embedding 向量包含非有限值（NaN/Inf）")
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 0 else arr


def _resolve_query_timeout_ms() -> int:
    """安全解析線上查詢的 GEMINI_TIMEOUT_MS，並確保不低於 10 秒下限。"""
    raw = os.getenv("GEMINI_TIMEOUT_MS")
    if raw is None:
        return DEFAULT_QUERY_TIMEOUT_MS
    try:
        return max(int(raw), _MIN_TIMEOUT_MS)
    except ValueError:
        logger.warning(
            "GEMINI_TIMEOUT_MS 格式無效（%r），改用預設值 %d ms",
            raw, DEFAULT_QUERY_TIMEOUT_MS,
        )
        return DEFAULT_QUERY_TIMEOUT_MS


def clear_index_cache(db_path: Optional[str] = None) -> None:
    """清除記憶體向量索引快取（指定 db_path 則僅清除該檔案）。"""
    with _index_cache_lock:
        if db_path is None:
            _index_cache.clear()
        else:
            _index_cache.pop(os.path.abspath(db_path), None)


def _db_file_sig(db_path: str) -> Optional[tuple[int, int, int, int]]:
    """取得 DB 主檔與 WAL 檔（若存在）的 (mtime_ns, size) 指紋。"""
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    try:
        wal = os.stat(f"{db_path}-wal")
        wal_sig = (wal.st_mtime_ns, wal.st_size)
    except OSError:
        wal_sig = (0, 0)
    return (st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1])


def embed_texts(
    texts: list[str],
    *,
    task_type: str,
) -> Optional[list[np.ndarray]]:
    """呼叫 Gemini 取得正規化後的向量；不可用時回傳 None。

    task_type 要與用途相符：建索引用 RETRIEVAL_DOCUMENT，
    查詢用 RETRIEVAL_QUERY —— 兩者的向量空間是對齊的，但方向不同。

    線上查詢（RETRIEVAL_QUERY）遇到 429 不等待重試且套用 GEMINI_TIMEOUT_MS，
    避免阻塞超過 LINE 30 秒 reply token 期限；批次建索引則固定使用 60 秒並等待重試。
    """
    api_key = os.getenv("GEMINI_API_KEY", "")
    if not api_key or not texts:
        return None

    from google import genai
    from google.genai import types

    is_query = task_type == "RETRIEVAL_QUERY"
    should_retry = not is_query
    timeout_ms = _resolve_query_timeout_ms() if is_query else DEFAULT_INDEX_TIMEOUT_MS

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=timeout_ms),
    )
    model = os.getenv("GEMINI_EMBED_MODEL", EMBED_MODEL)
    config = types.EmbedContentConfig(
        task_type=task_type, output_dimensionality=DIMS
    )

    max_attempts = _MAX_RETRIES if should_retry else 1
    for attempt in range(max_attempts):
        try:
            response = client.models.embed_content(
                model=model, contents=texts, config=config
            )
            return [_normalize(e.values) for e in response.embeddings]
        except Exception as exc:
            # 建索引時很容易打到每分鐘配額；這是暫時的，等一下就好。
            # 線上查詢路徑則快速失敗退回舊行為，避免超過 LINE reply 時限。
            if should_retry and ("RESOURCE_EXHAUSTED" in str(exc) or "429" in str(exc)):
                if attempt < max_attempts - 1:
                    logger.info(
                        "配額已滿，%d 秒後重試（%d/%d）",
                        _RETRY_DELAY_SEC, attempt + 1, max_attempts - 1,
                    )
                    time.sleep(_RETRY_DELAY_SEC)
                    continue
            logger.warning("Embedding 失敗（%s）：%s", type(exc).__name__, str(exc)[:200])
            return None
    return None


def build_index(db_path: str, *, rebuild: bool = False) -> dict[str, int]:
    """為所有有 review 的酒譜建立／更新向量索引。

    只處理 review 有變動的（比對 source_hash），所以重爬後再跑一次很便宜。
    rebuild=True 會忽略既有 hash 全部重算。
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_DDL)

        # 清理已刪除或 review 被清空的孤兒向量，避免檢索時撈到無效 ID
        with conn:
            conn.execute(
                "DELETE FROM cocktail_embeddings"
                " WHERE cocktail_id NOT IN ("
                "   SELECT id FROM cocktails WHERE review IS NOT NULL AND review != ''"
                " )"
            )

        rows = conn.execute(
            "SELECT id, review FROM cocktails WHERE review IS NOT NULL AND review != ''"
        ).fetchall()
        existing = {
            r["cocktail_id"]: r["source_hash"]
            for r in conn.execute("SELECT cocktail_id, source_hash FROM cocktail_embeddings")
        }

        pending = [
            (r["id"], r["review"])
            for r in rows
            if rebuild or existing.get(r["id"]) != _source_hash(r["review"])
        ]
        stats = {"總數": len(rows), "需更新": len(pending), "已寫入": 0, "失敗": 0}
        logger.info("向量索引：共 %d 筆，需更新 %d 筆", len(rows), len(pending))

        for start in range(0, len(pending), BATCH_SIZE):
            batch = pending[start : start + BATCH_SIZE]
            vectors = embed_texts([text for _, text in batch], task_type="RETRIEVAL_DOCUMENT")
            if vectors is None or len(vectors) != len(batch):
                stats["失敗"] += len(batch)
                continue
            with conn:
                conn.executemany(
                    "INSERT INTO cocktail_embeddings"
                    " (cocktail_id, vector, dims, source_hash, created_at)"
                    " VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)"
                    " ON CONFLICT(cocktail_id) DO UPDATE SET"
                    " vector=excluded.vector, dims=excluded.dims,"
                    " source_hash=excluded.source_hash, created_at=CURRENT_TIMESTAMP",
                    [
                        (cid, vec.tobytes(), DIMS, _source_hash(text))
                        for (cid, text), vec in zip(batch, vectors)
                    ],
                )
            stats["已寫入"] += len(batch)
            logger.info("  已處理 %d/%d", stats["已寫入"], len(pending))
            # 節流：配額按每筆 content 計，不隔一下就會在第 30 批左右撞上限
            if start + BATCH_SIZE < len(pending):
                time.sleep(_BATCH_INTERVAL_SEC)
    finally:
        conn.close()
        clear_index_cache(db_path)

    return stats


def load_index(conn: sqlite3.Connection) -> tuple[list[int], Optional[np.ndarray]]:
    """讀出整份索引：(cocktail_id 清單, 形狀為 (N, DIMS) 的矩陣)。

    索引表可能根本不存在（DB 是爬蟲建的，從沒跑過 build_index），
    這是正常狀態而非錯誤 —— 當成空索引處理，讓呼叫端退回舊行為。
    """
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cocktail_embeddings'"
    ).fetchone()
    if not table_exists:
        return [], None

    rows = conn.execute(
        "SELECT cocktail_id, vector FROM cocktail_embeddings WHERE dims = ?", (DIMS,)
    ).fetchall()
    if not rows:
        return [], None

    expected_bytes = DIMS * np.dtype(np.float32).itemsize
    ids: list[int] = []
    blobs: list[bytes] = []
    skipped = 0
    for r in rows:
        blob = r[1]
        if isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == expected_bytes:
            ids.append(r[0])
            blobs.append(bytes(blob))
        else:
            skipped += 1
    if skipped:
        logger.warning("略過 %d 筆長度異常的向量 BLOB（預期 %d bytes）", skipped, expected_bytes)
    if not ids:
        return [], None

    matrix = np.frombuffer(b"".join(blobs), dtype=np.float32)
    return ids, matrix.reshape(len(ids), DIMS)


def _load_index_cached(
    db_path: str, conn: sqlite3.Connection
) -> tuple[list[int], Optional[np.ndarray]]:
    """優先從記憶體快取讀取向量索引；若檔案更新或尚未快取則從 SQLite 載入。"""
    key = os.path.abspath(db_path)
    sig = _db_file_sig(key)
    if sig is not None:
        with _index_cache_lock:
            cached = _index_cache.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1], cached[2]

    ids, matrix = load_index(conn)
    if matrix is not None and sig is not None:
        with _index_cache_lock:
            _index_cache[key] = (sig, ids, matrix)
    return ids, matrix


def _top_k_indices(scores: np.ndarray, k: int) -> np.ndarray:
    """用 argpartition 以 O(N + k log k) 取出分數最高的 k 個索引（由高到低）。"""
    n = len(scores)
    if k <= 0 or n == 0:
        return np.empty(0, dtype=np.intp)
    if k >= n:
        return np.argsort(-scores)
    part = np.argpartition(-scores, k - 1)[:k]
    return part[np.argsort(-scores[part])]


def search(
    db_path: str,
    query: str,
    *,
    limit: int = 10,
    candidate_ids: Optional[list[int]] = None,
) -> Optional[list[dict[str, Any]]]:
    """風味語意檢索。索引不存在或 API 不可用時回傳 None（讓呼叫端退回舊行為）。

    candidate_ids 用來與結構化條件組合：「琴酒做的，苦苦的」應該先用
    query_cocktails 篩出琴酒調酒，再在那個子集裡做風味排序 —— 否則純語意
    檢索會回傳一堆不含琴酒的苦味酒。傳 None 代表在全庫裡找。
    """
    if limit <= 0:
        return []

    vectors = embed_texts([query], task_type="RETRIEVAL_QUERY")
    if not vectors:
        return None

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ids, matrix = _load_index_cached(db_path, conn)
        if matrix is None:
            logger.info("向量索引尚未建立，語意檢索略過")
            return None

        if candidate_ids is not None:
            allowed = set(candidate_ids)
            keep = [i for i, cid in enumerate(ids) if cid in allowed]
            if not keep:
                return []
            ids = [ids[i] for i in keep]
            matrix = matrix[keep]

        # 兩邊都已正規化，點積即 cosine 相似度
        scores = matrix @ vectors[0]
        top = _top_k_indices(scores, limit)
        top_ids = [ids[i] for i in top]

        placeholders = ",".join("?" * len(top_ids))
        found = {
            r["id"]: dict(r)
            for r in conn.execute(
                f"SELECT id, name, review, rating_value, abv, sweet_sour"
                f" FROM cocktails WHERE id IN ({placeholders})",
                top_ids,
            )
        }
    finally:
        conn.close()

    # 依相似度排序輸出（SQL 的 IN 不保證順序）
    results = []
    for idx in top:
        row = found.get(ids[idx])
        if row:
            row["score"] = float(scores[idx])
            results.append(row)
    return results
