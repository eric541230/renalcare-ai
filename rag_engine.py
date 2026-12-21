import math
import os
import re
from google import genai
from google.genai import types

# 預設模型：gemini-embedding-001 (768 維 MRL，支援中文與多語系精準檢索)
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIM = 768
SIMILARITY_THRESHOLD = 0.68  # 門檻：高於此值才視為命中權威指引


def _normalize_l2(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 0 else vec


def get_embedding(
    text: str,
    task_type: str = "RETRIEVAL_QUERY",
    gemini_client=None,
) -> list[float]:
    """呼叫 Gemini Embedding API 並回傳 L2 正規化後的 768 維向量"""
    client = gemini_client or genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    resp = client.models.embed_content(
        model=EMBED_MODEL,
        contents=text,
        config=types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=EMBED_DIM,
        ),
    )
    return _normalize_l2(resp.embeddings[0].values)


def should_query_rag(user_text: str) -> bool:
    """輕量快篩：純粹數字記帳短句跳過檢索，保留給諮詢、異常或照護問題"""
    text = (user_text or "").strip()
    if len(text) < 4:
        return False
    # 若包含疑問詞、症狀、營養、血檢或泌尿關鍵字，必定走 RAG
    trigger_keywords = (
        "嗎", "?", "？", "怎麼", "為什麼", "可以", "建議", "標準", "正常",
        "磷", "處方", "乾糧", "濕糧", "罐頭", "灌水", "喝水", "補水",
        "不吃", "挑食", "嘔吐", "貧血", "牙齦", "血鉀", "發炎", "體重",
        "腎", "BUN", "CREA", "SDMA", "HCT", "fSAA",
        "尿", "砂盆", "血尿", "頻尿", "緊迫", "壓力", "看醫生", "回診", "保母"
    )
    if any(k in text for k in trigger_keywords):
        return True
    # 純短句且像「吃120g 喝100ml」則跳過檢索以省延遲
    if len(text) <= 18 and re.search(r"\d+\s*(g|克|ml|毫升|kg|公斤)", text, re.I):
        return False
    return True


def retrieve_vet_guidelines(
    supabase_client,
    user_text: str,
    gemini_client=None,
    threshold: float = SIMILARITY_THRESHOLD,
    top_k: int = 3,
) -> dict:
    """
    門檻分流檢索：
    - 命中 (hit=True)：回傳對應權威段落與來源清單，供 LLM 嚴格引用
    - 未命中 (hit=False)：回傳空結果，交由一般 Gen AI 安全模式接手
    """
    if not should_query_rag(user_text):
        return {"hit": False, "chunks": [], "sources": [], "context_block": ""}

    try:
        query_vec = get_embedding(
            user_text,
            task_type="RETRIEVAL_QUERY",
            gemini_client=gemini_client,
        )
        res = supabase_client.rpc(
            "match_vet_guidelines",
            {
                "query_embedding": query_vec,
                "match_threshold": threshold,
                "match_count": top_k,
            },
        ).execute()

        rows = res.data or []
        if not rows:
            return {"hit": False, "chunks": [], "sources": [], "context_block": ""}

        sources = list(dict.fromkeys(r["source_name"] for r in rows))
        lines = ["【已命中之權威獸醫指引（請優先依據下列內容回答，並在回覆結尾附上出處）】"]
        for i, r in enumerate(rows, 1):
            sim_pct = round(float(r.get("similarity", 0)) * 100, 1)
            lines.append(
                f"{i}. [{r['source_name']}｜{r['title']}]（相關度 {sim_pct}%）：{r['content']}"
            )
        return {
            "hit": True,
            "chunks": rows,
            "sources": sources,
            "context_block": "\n".join(lines),
        }
    except Exception as e:
        # 容錯降級：向量庫短暫異常時不中斷主對話
        print(f"[RAG Fallback] retrieval skipped due to error: {e}")
        return {"hit": False, "chunks": [], "sources": [], "context_block": ""}