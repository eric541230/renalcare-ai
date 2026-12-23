import time
import os
import re
import json
from datetime import datetime, timezone, timedelta
from typing import Optional, Literal
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from supabase import create_client, Client
from rag_engine import retrieve_vet_guidelines

load_dotenv()

# 自動備援模型清單（遇到 503 塞車時自動切換下一個）
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

# 初始化 Gemini 與 Supabase 客戶端（設定 25 秒逾時與快速失敗，避免卡死）
ai_client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY"),
    http_options=types.HttpOptions(
        timeout=25_000,  # 單次 HTTP 請求上限 25 秒（單位為毫秒）
        retry_options=types.HttpRetryOptions(
            attempts=2,       # 將底層重試從預設 5 次降為 2 次，快速切換備援模型
            initial_delay=1.0,
            max_delay=4.0,
        ),
    ),
)
supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def call_gemini(contents, config=None, max_rounds: int = 3):
    last_err = None
    for round_idx in range(max_rounds):
        for m in MODELS:
            try:
                return ai_client.models.generate_content(
                    model=m, contents=contents, config=config
                )
            except Exception as e:
                last_err = e
                print(f"[備援提示] 第 {round_idx + 1} 輪 {m} 忙碌或不可用（{type(e).__name__}），切換下一個...", flush=True)
        if round_idx < max_rounds - 1:
            wait_sec = 2 ** (round_idx + 1)
            print(f"[重試等待] 所有模型暫時壅塞，{wait_sec} 秒後重試...")
            time.sleep(wait_sec)
    raise last_err


# 保留供影像判讀與醫院端摘要使用的基礎安全準則
CLINICAL_GUIDELINES = """
【高齡腎貓照護與共病安全基準】
1. 低壓力照護 (Cat Friendly)：高齡腎貓對運輸與醫院環境極度敏感，應透過居家連續追蹤與獸醫遠距協同分流，減少非必要就醫緊迫。
2. 腎臟與 IRIS 分級參考：Stage 2 (CREA 1.6-2.8 mg/dL, SDMA 18-25 ug/dL)，血磷控制目標應 < 4.6 mg/dL。
3. 常見共病指標（貧血／發炎／電解質）：
  - 貧血 (CBC)：腎臟 EPO 減少易併發非再生性貧血，貓 HCT/PCV < 28% 須密切留意，< 20% 屬高風險；牙齦蒼白亦為居家觀察線索。
  - 發炎與口炎：WBC 異常或 fSAA 升高提示體內發炎/感染；尿毒易引發牙齦紅腫口炎，常導致突然拒食。
  - 電解質：多尿易致低血鉀（K+ < 3.5 mEq/L），可能造成無力、食慾低落。
4. 營養、體態與水分管理：維持穩定體重與肌肉量（BCS 1-9 分、MCS 肌肉評分）是關鍵；建議高含水腎臟處方濕糧或少量多餐溫熱食物，確保每日飲水達標（約 40-60 ml/kg）。
5. 紅旗警訊 (Red Flags)：體重較基準下降 >= 5%、連續 > 24 小時完全拒食、頻繁嘔吐、排尿困難/無尿、牙齦嚴重蒼白或泛黃、極度嗜睡或呼吸急促，必須立即聯繫獸醫評估。
6. 醫療界線：AI 僅提供照護趨勢整理與就醫分流參考，嚴禁進行醫療診斷、開立處方或建議調整藥物劑量。
"""

# 一般模式（未命中 RAG 時使用）的安全邊界，避免未檢索卻硬塞特定指南名稱
GENERAL_SAFETY_BASELINE = """
【居家照護安全底線】
1. 以低壓力、溫柔陪伴為原則，避免建議強迫灌水或強行灌食。
2. 關注飲食、飲水、體重、排尿與精神變化，並結合毛孩歷史紀錄與最新醫囑給予實用觀察方向。
3. 嚴格醫療界線：僅供居家照護紀錄與就醫溝通參考，嚴禁進行醫療診斷、開立藥品或建議自行調整處方劑量。
"""


class LogExtraction(BaseModel):
    food_g: Optional[float] = None
    water_ml: Optional[float] = None
    weight_kg: Optional[float] = None
    is_anxious: bool = False
    summary_note: str = ""


class UnifiedCareResponse(BaseModel):
    has_care_log: bool = Field(
        description="若訊息包含本次食量、飲水、體重數值，或具體的排泄/嘔吐/精神/食慾/牙齦/步態等日常照護狀況回報，設為 true；若純屬一般照護提問、飲食諮詢或閒聊，設為 false。"
    )
    food_g: Optional[float] = Field(default=None, description="本次或今日攝食量（公克 g），無則 null")
    water_ml: Optional[float] = Field(default=None, description="本次或今日飲水量（毫升 ml），無則 null")
    weight_kg: Optional[float] = Field(default=None, description="本次測量體重（公斤 kg），無則 null")
    is_anxious: bool = Field(default=False, description="發訊者是否顯露焦慮、疲憊、擔心或自責情緒")
    is_abnormal_observation: bool = Field(
        default=False,
        description="若訊息提及任何臨床異常徵兆（如嘔吐、拉肚子、血尿、排尿困難、明顯拒食/食量驟減、精神極差、躲藏發抖、牙齦蒼白/紅腫流口水、步態不穩等），設為 true；正常吃喝紀錄或純諮詢設為 false。",
    )
    alert_summary: str = Field(
        default="",
        description="僅當 is_abnormal_observation 為 true 時，用 20～40 字精簡摘要異常重點（供推播通知主人），否則填空字串。",
    )
    summary_note: str = Field(default="", description="一句話精簡摘要本次訊息重點")
    reply_text: str = Field(
        description="直接回覆給飼主或保母的繁體中文自然對話內容，語氣溫暖親切、像有經驗的腎貓照護夥伴，不須僵硬條列系統欄位。"
    )


class ExtraLabMetric(BaseModel):
    name: str = Field(description="其他重要血檢或尿檢指標名稱（如 RBC、MCV、NEU、PLT、Na+、Cl-、ALB、GLOB、TBIL、GLU、UPC、比重 USG）")
    value: Optional[float] = Field(default=None, description="數值（若非數字填 null）")
    unit: str = Field(default="", description="單位")
    flag: Literal["normal", "high", "low", "unknown"] = Field(
        default="unknown", description="相對於報告參考區間的高低狀態"
    )


class UnifiedImageAnalysis(BaseModel):
    image_type: Literal["blood_test", "pet_food_label", "cat_gum_check", "cat_body_check", "other"] = Field(
        description=(
            "圖片類型判斷：各類血檢/尿檢報告選 blood_test；貓罐頭或飼料營養標示選 pet_food_label；"
            "翻開貓咪嘴唇拍攝牙齦/口腔選 cat_gum_check；拍攝貓咪全身俯視/側面體態身形選 cat_body_check；其餘選 other。"
        )
    )
    # 1. 全套血檢欄位（僅 blood_test 時填寫）
    panel_type: Optional[Literal["renal", "cbc", "inflammation", "biochem", "comprehensive", "urinalysis"]] = Field(
        default=None, description="報告類型：純腎臟/血球CBC/發炎fSAA/一般生化/綜合全套/尿檢"
    )
    test_date: Optional[str] = Field(default=None, description="檢驗日期，格式 YYYY-MM-DD；未標示填 null")
    bun: Optional[float] = Field(default=None, description="BUN / UREA 血中尿素氮（mg/dL）")
    crea: Optional[float] = Field(default=None, description="CREA / Creatinine 肌酸酐（mg/dL）")
    sdma: Optional[float] = Field(default=None, description="SDMA（ug/dL）")
    phosphorus: Optional[float] = Field(default=None, description="PHOS / Phosphorus 血磷（mg/dL）")
    hct: Optional[float] = Field(default=None, description="HCT / PCV 血容比（%，貧血核心指標）")
    hgb: Optional[float] = Field(default=None, description="HGB 血紅素（g/dL）")
    wbc: Optional[float] = Field(default=None, description="WBC 白血球總數（K/uL 或 10^9/L，發炎感染核心指標）")
    fsaa: Optional[float] = Field(default=None, description="fSAA / SAA 貓血清澱粉樣蛋白 A（ug/mL，發炎指標）")
    potassium: Optional[float] = Field(default=None, description="K / K+ 血鉀（mEq/L 或 mmol/L）")
    alt: Optional[float] = Field(default=None, description="ALT / GPT 肝指數（U/L）")
    other_metrics: list[ExtraLabMetric] = Field(
        default_factory=list, description="報告上其他有標示紅字或關鍵的血檢指標（最多列 12 項重要項目）"
    )

    # 2. 罐頭掃雷欄位（僅 pet_food_label 時填寫）
    product_name: Optional[str] = Field(default=None, description="辨識到的品牌或罐頭名稱")
    dry_matter_phosphorus_pct: Optional[float] = Field(default=None, description="乾物磷百分比（%），無法計算填 null")
    phosphorus_mg_per_100kcal: Optional[float] = Field(default=None, description="每 100 大卡磷含量（mg/100kcal），無法計算填 null")
    suitability_level: Optional[Literal["適合", "需留意", "不建議", "標示不足"]] = Field(
        default=None, description="對目前腎貓分級的適宜度評估"
    )

    # 3. 牙齦與體態判讀欄位
    gum_color: Optional[Literal["pink", "pale_or_white", "yellow", "bright_red_inflamed", "unclear"]] = Field(
        default=None, description="僅 cat_gum_check 填寫：粉紅健康/蒼白偏白(貧血疑慮)/泛黃(黃疸疑慮)/紅腫發炎(口炎疑慮)/光線不佳無法判讀"
    )
    bcs_estimate: Optional[str] = Field(
        default=None, description="僅 cat_body_check 填寫：預估體態區間（如 '3/9 偏瘦'、'5/9 理想'）與肌肉量觀察"
    )

    # 4. 異常通知與回覆
    is_abnormal_finding: bool = Field(
        default=False,
        description="若血檢出現明顯紅字異常、牙齦呈現蒼白/泛黃/明顯紅腫潰瘍、或體態明顯過瘦/嚴重肌少症，設為 true；其餘設為 false。",
    )
    alert_summary: str = Field(
        default="",
        description="僅當 is_abnormal_finding 為 true 時，用 20～45 字摘要異常重點（供推播通知主人），否則填空字串。",
    )
    reply_text: str = Field(
        description="直接回覆給飼主或保母的繁體中文分析結果，條理清楚、口吻溫暖實用（180～320字）。"
    )


# === 1. 確定性安全護欄（文字＋體重＋食量）===
def check_red_flags(
    cat_id: int,
    raw_text: str = "",
    latest_weight: Optional[float] = None,
    cat_data: Optional[dict] = None,
    recent_logs_data: Optional[list] = None,
) -> dict:
    reasons = []
    urgent_keywords = [
        "吐血", "抽搐", "尿不出來", "排尿困難", "一整天沒尿", "呼吸困難", "張口呼吸",
        "癱軟", "昏迷", "牙齦發白", "牙齦蒼白", "牙齦很白", "牙齦發黃",
    ]
    for kw in urgent_keywords:
        if kw in raw_text:
            reasons.append(f"偵測到急症關鍵字：「{kw}」")

    cat = cat_data or supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    recent_logs = recent_logs_data if recent_logs_data is not None else (
        supabase.table("daily_logs")
        .select("food_g, weight_kg")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(10)
        .execute()
        .data
    )

    if cat:
        current_w = latest_weight
        if current_w is None:
            current_w = next((r["weight_kg"] for r in recent_logs if r.get("weight_kg") is not None), None)

        if current_w and cat.get("baseline_weight_kg"):
            drop_pct = (cat["baseline_weight_kg"] - current_w) / cat["baseline_weight_kg"] * 100
            if drop_pct >= 5.0:
                reasons.append(
                    f"體重較基準 ({cat['baseline_weight_kg']}kg) 下降 {drop_pct:.1f}%（達 5% 紅旗門檻）"
                )

        if cat.get("target_food_g"):
            valid_foods = [r["food_g"] for r in recent_logs if r.get("food_g") is not None][:2]
            if len(valid_foods) >= 2 and all(f < cat["target_food_g"] * 0.5 for f in valid_foods):
                reasons.append("連續兩次紀錄攝食量低於目標 50%")

    return {
        "is_red_flag": len(reasons) > 0,
        "reasons": reasons,
        "mandatory_warning": (
            "⚠️ 【確定性安全護欄警示】系統偵測到高風險指標：" + "；".join(reasons) +
            "。為避免延誤病情，建議立即聯繫合作動物醫院進行專業分流評估（本系統僅供照護追蹤，不取代獸醫診斷）。"
        ) if reasons else "",
    }


# === 2. 門檻分流 RAG ＋ 單次呼叫引擎（提取寫庫 ＋ 循證/一般問答 ＋ 異常通知判斷）===
def handle_owner_message(
    cat_id: int,
    user_text: str,
    recorder_name: str = "飼主",
    recorder_role: str = "owner",
) -> dict:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    logs_res = (
        supabase.table("daily_logs")
        .select("timestamp, recorder_role, food_g, water_ml, weight_kg, mood_note", count="exact")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(7)
        .execute()
    )
    recent_logs = logs_res.data or []
    total_logs = logs_res.count or len(recent_logs)

    try:
        labs = (
            supabase.table("medical_records")
            .select("test_date, panel_type, bun, crea, sdma, phosphorus, extra_metrics")
            .eq("cat_id", cat_id)
            .order("test_date", desc=True)
            .limit(3)
            .execute()
            .data
        )
    except Exception:
        labs = []

    # Step 1: 前置向量檢索 (Threshold-Gated RAG，約 0.25 秒；純記帳短句自動跳過)
    rag_result = retrieve_vet_guidelines(
        supabase_client=supabase,
        user_text=user_text,
        gemini_client=ai_client,
    )

    # Step 2: 依 RAG 命中結果動態組裝知識區段與引用規則（單次 LLM 生成）
    if rag_result["hit"]:
        sources_str = "、".join(rag_result["sources"])
        knowledge_section = f"""
{rag_result["context_block"]}

【循證引用規則（RAG 已命中）】
- 請優先依據上述權威獸醫指引內容給予科學、溫和且具同理心的建議。
- 請在 reply_text 的最末行加上「📚 參考依據：{sources_str}」。
- 嚴禁捏造清單之外的其他指南名稱。
"""
    else:
        knowledge_section = f"""
{GENERAL_SAFETY_BASELINE}

【一般回覆規則（RAG 未命中特定條目）】
- 本次訊息未命中特定權威知識條目，請結合毛孩檔案與近期紀錄，以一般安全照護與同理心自然回覆。
- 嚴禁在 reply_text 中自行杜撰或加上「📚 參考依據：」或任何指南名稱。
"""

    role_label = "代顧保母" if recorder_role == "sitter" else "飼主"

    unified_prompt = f"""
你是「RenalCare AI」，一位專業、溫暖且懂貓的高齡腎貓與慢病貓居家照護 AI 夥伴（同時關注腎臟、貧血、發炎、口炎與泌尿道健康）。
請在「單一次思考」中完成：(1) 判斷是否為照護紀錄並提取數值，(2) 判斷是否出現臨床異常徵兆，(3) 生成自然有溫度的繁體中文對話回覆。

{knowledge_section}

【毛孩檔案】
- 名字：{cat.get('name', '毛孩')}（{cat.get('age_years', '?')}歲，{cat.get('ckd_stage', 'CKD')}）
- 基準體重：{cat.get('baseline_weight_kg')} kg｜每日目標：食量 {cat.get('target_food_g')}g、飲水 {cat.get('target_water_ml')}ml
- 共病與照護備註：{cat.get('notes') or '無'}
- 獸醫診後醫囑與營養計畫：{cat.get('vet_care_plan') or '尚無特定醫囑'}
- 已累積照護紀錄：{total_logs} 筆

【最近 7 筆照護紀錄（新到舊）】
{json.dumps(recent_logs, ensure_ascii=False)}

【最新血檢與共病紀錄（含腎臟／貧血／發炎）】
{json.dumps(labs, ensure_ascii=False) if labs else "尚無血檢紀錄"}

【本次發訊資訊】
- 發訊者：{recorder_name}（角色：{role_label}）
- 訊息內容：{user_text}

【回覆風格與規則】
1. 像真人照護顧問自然對話，篇幅控制在 120～260 字，適合手機 LINE 閱讀。
2. 若對方在回報食量／飲水／體重或身體狀況：自然確認已記下數據；若有缺口可溫柔提醒補水或少量多餐技巧。
3. 若對方在提問（包含腎指數、貧血、發炎、口炎、營養混餵或泌尿道問題）：請結合上方知識與最新血檢給出具體實用的居家觀察建議。
4. 若發訊者表現出焦慮或自責（is_anxious=True）：先真誠同理安撫，肯定對方已細心累積 {total_logs} 次照護紀錄。
5. 若角色為「代顧保母」：以協助代顧的實務口吻提醒操作重點，絕不提及飼主私人的情緒紀錄；若發現異常（is_abnormal_observation=True），溫和告知系統已同步通知主人。
6. 嚴格醫療界線：絕不進行醫療診斷、不開藥、不建議自行調整藥物劑量。
"""

    res = call_gemini(
        contents=unified_prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=UnifiedCareResponse,
            temperature=0.4,
        ),
    )
    parsed = UnifiedCareResponse.model_validate_json(res.text)

    should_log = parsed.has_care_log or any(
        v is not None for v in (parsed.food_g, parsed.water_ml, parsed.weight_kg)
    )

    if should_log:
        new_row = {
            "cat_id": cat_id,
            "recorder_name": recorder_name,
            "recorder_role": recorder_role,
            "food_g": parsed.food_g,
            "water_ml": parsed.water_ml,
            "weight_kg": parsed.weight_kg,
            "mood_note": user_text,
        }
        supabase.table("daily_logs").insert(new_row).execute()
        recent_logs = [new_row] + recent_logs

    guardrail = check_red_flags(
        cat_id=cat_id,
        raw_text=user_text,
        latest_weight=parsed.weight_kg,
        cat_data=cat,
        recent_logs_data=recent_logs,
    )

    final_reply = parsed.reply_text.strip()

    # 若 RAG 命中但模型漏寫結尾出處，由程式確定性補齊，確保可溯源一致性
    if rag_result["hit"] and rag_result["sources"] and "參考依據" not in final_reply:
        final_reply = f"{final_reply}\n\n📚 參考依據：{'、'.join(rag_result['sources'])}"

    if guardrail["is_red_flag"]:
        final_reply = f"{guardrail['mandatory_warning']}\n\n{final_reply}"

    # 決定是否需要觸發「保母異常推播給主人」
    should_notify_owner = guardrail["is_red_flag"] or parsed.is_abnormal_observation
    alert_parts = []
    if guardrail["reasons"]:
        alert_parts.append("；".join(guardrail["reasons"]))
    if parsed.alert_summary:
        alert_parts.append(parsed.alert_summary)
    alert_summary = "｜".join(alert_parts) if alert_parts else (user_text[:60] if should_notify_owner else "")

    return {
        "logged": should_log,
        "extracted": {
            "food_g": parsed.food_g,
            "water_ml": parsed.water_ml,
            "weight_kg": parsed.weight_kg,
            "is_anxious": parsed.is_anxious,
            "summary_note": parsed.summary_note,
        },
        "rag": {
            "hit": rag_result["hit"],
            "sources": rag_result["sources"],
            "match_count": len(rag_result["chunks"]),
        },
        "guardrail": guardrail,
        "should_notify_owner": should_notify_owner,
        "alert_summary": alert_summary,
        "reply_text": final_reply,
    }


# === 3. 合作醫院端 SOAP 摘要（整合腎臟＋貧血＋發炎＋嚴格過濾情緒）===
def generate_vet_soap(cat_id: int) -> dict:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    logs = (
        supabase.table("daily_logs")
        .select("timestamp, recorder_role, food_g, water_ml, weight_kg")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(14)
        .execute()
        .data
    )
    labs = (
        supabase.table("medical_records")
        .select("test_date, panel_type, bun, crea, sdma, phosphorus, extra_metrics")
        .eq("cat_id", cat_id)
        .order("test_date", desc=True)
        .limit(5)
        .execute()
        .data
    )

    guardrail = check_red_flags(cat_id, cat_data=cat, recent_logs_data=logs)
    his_payload = {
        "cat_profile": cat,
        "red_flag_status": guardrail,
        "recent_14d_logs": logs,
        "blood_tests": labs,
    }

    soap_prompt = f"""
請將以下標準化居家照護 JSON 數據，轉譯為獸醫師 30 秒可讀完的「繁體中文一頁式 SOAP 摘要」：
- S (Subjective)：客觀行為與飲食趨勢摘要（不包含飼主私人情緒）
- O (Objective)：體重變化百分比、近 14 天平均攝食/飲水、最新血檢數值對比（包含腎指數，以及若有紀錄之貧血 HCT、發炎 WBC/fSAA、血鉀等共病指標）
- A (Assessment 風險分流提示)：標註是否觸發紅旗或共病警訊，提供「居家觀察 vs. 建議回診」之資訊整理（禁止越界下診斷）
- P (Plan 照護協同建議)：依據 2026 iCatCare 與 IRIS 指南列出待與獸醫確認的照護重點

數據：{json.dumps(his_payload, ensure_ascii=False)}
"""
    res = call_gemini(contents=soap_prompt)
    return {"his_json": his_payload, "soap_markdown": res.text.strip()}


# === 4. 代顧保母端 SOP 生成 ===
def generate_sitter_sop(cat_id: int) -> str:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    prompt = f"""
請為臨時協助照顧高齡腎貓「{cat['name']}」({cat['age_years']}歲, {cat['ckd_stage']}) 的到府保母，生成一份簡明易懂的【低壓力代顧 SOP 清單】（Markdown 格式）：
- 每日目標：食量 {cat['target_food_g']}g、飲水 {cat['target_water_ml']}ml
- 共病與照護備註：{cat.get('notes') or '無'}
- 獸醫最新診後醫囑與營養計畫：{cat.get('vet_care_plan') or '依一般腎貓低壓力原則照護'}
- 包含：嚴格遵照上方獸醫營養計畫的餵食與補水技巧、低壓力互動原則、以及必須立刻拍照或文字回報的紅旗狀況（含拒食、嘔吐、牙齦蒼白或異常排尿）。
"""
    return call_gemini(contents=prompt).text.strip()


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


# === 5. 多模態圖片自動分流：全套血檢 OCR ＋ 罐頭掃雷 ＋ 牙齦健康 ＋ 體態評估 ===
def handle_image_message(
    cat_id: int,
    image_bytes: bytes,
    recorder_name: str = "飼主",
    recorder_role: str = "owner",
) -> dict:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    try:
        prev_labs = (
            supabase.table("medical_records")
            .select("test_date, panel_type, bun, crea, sdma, phosphorus, extra_metrics")
            .eq("cat_id", cat_id)
            .order("test_date", desc=True)
            .limit(3)
            .execute()
            .data
        )
    except Exception:
        prev_labs = []

    today_tw = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    mime_type = _detect_image_mime(image_bytes)
    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

    vision_prompt = f"""
你是「RenalCare AI」高齡腎貓多模態視覺照護助理。請先精準判斷這張圖片的類型，再依據對應規則輸出 JSON 與繁體中文回覆：

【參考準則】
{CLINICAL_GUIDELINES}

【毛孩檔案】
- 名字：{cat.get('name', '毛孩')}（{cat.get('age_years', '?')}歲，{cat.get('ckd_stage', 'CKD')}）
- 基準體重：{cat.get('baseline_weight_kg')} kg｜每日目標：食量 {cat.get('target_food_g')}g、飲水 {cat.get('target_water_ml')}ml
- 共病與照護備註：{cat.get('notes') or '無'}
- 獸醫診後醫囑與營養計畫：{cat.get('vet_care_plan') or '尚無特定醫囑'}

【歷史血檢紀錄（供趨勢對比）】
{json.dumps(prev_labs, ensure_ascii=False) if prev_labs else "尚無歷史血檢紀錄"}

【五類圖片自動分流規則】
1. 血檢／尿檢報告（blood_test）— 不限腎臟單，支援血球 CBC、生化、fSAA 發炎、離子、尿檢：
  - 精準提取 test_date（YYYY-MM-DD）、腎臟指標（BUN/CREA/SDMA/PHOS）、貧血指標（HCT/PCV、HGB）、發炎指標（WBC、fSAA）、血鉀（K+）、肝指數（ALT），以及其餘關鍵指標放入 other_metrics。
  - 若單位為 mmol/L 或 umol/L，請於欄位盡量換算為台灣動物醫院常用單位（BUN/CREA/PHOS 為 mg/dL，HCT 為 %）並在回覆說明。
  - 在 reply_text 中分區條列重點（腎臟／貧血／發炎／電解質與其他），並與歷史紀錄白話對比變化趨勢，嚴禁自行診斷或建議改藥。
2. 貓罐頭／飼料營養標示（pet_food_label）：
  - 讀取水分（%）、磷（% 或 mg）與熱量（kcal/100g），計算乾物磷比 = 磷(%) / (100 - 水分(%)) * 100 與 mg/100kcal。
  - 開頭標示燈號（🟢 適合 / 🟡 需留意 / 🔴 不建議 / ⚪ 標示不足）。未標示磷含量時務必誠實回答「標示不足」，不可猜測。
  - 若為一般商業主食罐，簡要提醒「低磷僅為指標之一，臨床腎臟處方飲食同時兼顧蛋白質消化率、EPA/DHA 與營養完整性，建議與主治獸醫確認是否適合搭配乾濕混餵」。
3. 貓咪牙齦與口腔照片（cat_gum_check）：
  - 觀察牙齦黏膜色澤（健康粉紅 vs. 蒼白發白提示貧血風險 vs. 泛黃提示黃疸風險）與牙齦邊緣有無紅腫潰瘍（尿毒性口炎風險）。
  - 必須在回覆提醒：「手機白平衡與室內黃光可能影響色澤判讀，建議於自然白光下拍攝；本結果僅供居家輔助篩檢，不能取代血檢 HCT 或獸醫觸診。」
  - 若判斷為蒼白、泛黃或明顯紅腫發炎，將 is_abnormal_finding 設為 true 並結合最新 HCT 紀錄提醒回診確認。
4. 貓咪體態全身照片（cat_body_check）：
  - 依國際 BCS（1～9 分）觀察俯視腰身與側面腹線，並提醒留意高齡腎貓常見的脊椎／骨盆肌肉流失（MCS）。
  - 必須提醒：「長毛或拍攝角度會影響視覺評估，建議搭配雙手輕摸肋骨與脊椎觸感做雙重確認。」
  - 若明顯過瘦（BCS <= 3）或顯著凹陷消瘦，將 is_abnormal_finding 設為 true。
5. 其他照片（other）：
  - 親切簡短回應，並提醒可直接拍「全套血檢報告」、「罐頭營養標示」、「自然光牙齦照」或「貓咪俯視／側面體態照」傳上來分析。
"""

    res = call_gemini(
        contents=[vision_prompt, image_part],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=UnifiedImageAnalysis,
            temperature=0.2,
        ),
    )
    parsed = UnifiedImageAnalysis.model_validate_json(res.text)

    saved_lab = False
    deterministic_alerts = []

    # --- A. 血檢報告建檔與跨系統確定性護欄 ---
    if parsed.image_type == "blood_test":
        has_any_lab_value = any(
            v is not None
            for v in (
                parsed.bun, parsed.crea, parsed.sdma, parsed.phosphorus,
                parsed.hct, parsed.hgb, parsed.wbc, parsed.fsaa, parsed.potassium, parsed.alt,
            )
        ) or len(parsed.other_metrics) > 0

        if has_any_lab_value:
            valid_date = (
                parsed.test_date
                if (parsed.test_date and re.match(r"^\d{4}-\d{2}-\d{2}$", parsed.test_date))
                else today_tw
            )
            extra_payload = {
                k: v for k, v in {
                    "hct_pct": parsed.hct,
                    "hgb_g_dl": parsed.hgb,
                    "wbc_k_ul": parsed.wbc,
                    "fsaa_ug_ml": parsed.fsaa,
                    "potassium_meq_l": parsed.potassium,
                    "alt_u_l": parsed.alt,
                }.items() if v is not None
            }
            if parsed.other_metrics:
                extra_payload["other_metrics"] = [m.model_dump() for m in parsed.other_metrics]

            supabase.table("medical_records").insert({
                "cat_id": cat_id,
                "test_date": valid_date,
                "panel_type": parsed.panel_type or "comprehensive",
                "bun": parsed.bun,
                "crea": parsed.crea,
                "sdma": parsed.sdma,
                "phosphorus": parsed.phosphorus,
                "extra_metrics": extra_payload,
            }).execute()
            saved_lab = True

            # 確定性跨系統安全檢查（不依賴 LLM 自由發揮）
            if parsed.phosphorus is not None and parsed.phosphorus >= 4.6:
                deterministic_alerts.append(f"血磷 {parsed.phosphorus} mg/dL（高於 4.6 控制目標）")
            if parsed.crea is not None and parsed.crea >= 2.9:
                deterministic_alerts.append(f"肌酸酐 CREA {parsed.crea} mg/dL（達 Stage 3 以上區間）")
            if parsed.sdma is not None and parsed.sdma >= 26:
                deterministic_alerts.append(f"SDMA {parsed.sdma} ug/dL（顯著偏高）")
            if parsed.hct is not None:
                if parsed.hct < 20.0:
                    deterministic_alerts.append(f"血容比 HCT {parsed.hct}%（重度貧血高風險，請盡速聯繫獸醫）")
                elif parsed.hct < 28.0:
                    deterministic_alerts.append(f"血容比 HCT {parsed.hct}%（偏低，有貧血傾向）")
            if parsed.hgb is not None and parsed.hgb < 8.0:
                deterministic_alerts.append(f"血紅素 HGB {parsed.hgb} g/dL（偏低，留意貧血）")
            if parsed.wbc is not None and (parsed.wbc > 19.5 or parsed.wbc < 5.5):
                deterministic_alerts.append(f"白血球 WBC {parsed.wbc}（超出常見區間，留意發炎或感染）")
            if parsed.fsaa is not None and parsed.fsaa > 5.0:
                deterministic_alerts.append(f"發炎指標 fSAA {parsed.fsaa}（升高，提示體內發炎反應）")
            if parsed.potassium is not None:
                if parsed.potassium < 3.5:
                    deterministic_alerts.append(f"血鉀 K+ {parsed.potassium} mEq/L（低血鉀，腎貓常見共病需評估補鉀）")
                elif parsed.potassium > 5.8:
                    deterministic_alerts.append(f"血鉀 K+ {parsed.potassium} mEq/L（高血鉀警訊，請立即聯繫獸醫）")
            if parsed.alt is not None and parsed.alt > 130:
                deterministic_alerts.append(f"肝指數 ALT {parsed.alt} U/L（偏高）")

    # --- B. 牙齦／體態影像摘要同步留存 daily_logs，方便長期追蹤 ---
    elif parsed.image_type in ("cat_gum_check", "cat_body_check"):
        tag = "牙齦健康觀察" if parsed.image_type == "cat_gum_check" else "體態 BCS 觀察"
        detail = parsed.gum_color or parsed.bcs_estimate or "已上傳影像評估"
        supabase.table("daily_logs").insert({
            "cat_id": cat_id,
            "recorder_name": recorder_name,
            "recorder_role": recorder_role,
            "mood_note": f"[影像-{tag}] {detail}｜{parsed.alert_summary or '常規紀錄'}",
        }).execute()

        if parsed.gum_color in ("pale_or_white", "yellow", "bright_red_inflamed"):
            gum_map = {
                "pale_or_white": "牙齦偏白／蒼白（建議留意貧血風險）",
                "yellow": "牙齦泛黃（建議留意黃疸／肝膽風險）",
                "bright_red_inflamed": "牙齦紅腫發炎（建議留意尿毒性口炎）",
            }
            deterministic_alerts.append(gum_map[parsed.gum_color])

    # 組合回覆與異常推播資訊
    final_reply = parsed.reply_text.strip()
    if saved_lab:
        final_reply = f"🩸 已自動辨識並同步建檔至「{cat.get('name', '毛孩')}」的雲端全套血檢紀錄！\n\n{final_reply}"
    if deterministic_alerts:
        alert_banner = (
            "⚠️ 【跨系統安全護欄提醒】偵測到需與獸醫確認之項目："
            + "；".join(deterministic_alerts)
            + "。建議攜帶紀錄與主治醫師討論後續照護計畫（不取代專業診斷）。"
        )
        final_reply = f"{alert_banner}\n\n{final_reply}"

    should_notify_owner = len(deterministic_alerts) > 0 or parsed.is_abnormal_finding
    alert_parts = []
    if deterministic_alerts:
        alert_parts.append("；".join(deterministic_alerts))
    if parsed.alert_summary:
        alert_parts.append(parsed.alert_summary)
    alert_summary = "｜".join(alert_parts) if alert_parts else ("影像偵測到需留意異常" if should_notify_owner else "")

    return {
        "image_type": parsed.image_type,
        "saved_lab": saved_lab,
        "extracted": parsed.model_dump(),
        "should_notify_owner": should_notify_owner,
        "alert_summary": alert_summary,
        "reply_text": final_reply,
    }


if __name__ == "__main__":
    print("=== 測試 1：RAG 命中與引用 ===")
    out_rag = handle_owner_message(1, "腎貓一定要100%吃處方糧嗎？可以強迫灌水嗎？", "飼主", "owner")
    print(f"RAG 命中：{out_rag['rag']}\n{out_rag['reply_text']}\n")

    print("=== 測試 2：文字異常偵測 ===")
    out = handle_owner_message(1, "咪醬剛才吐了兩次白沫，晚餐都沒吃", "保母小陳", "sitter")
    print(f"需推播主人：{out['should_notify_owner']}｜摘要：{out['alert_summary']}\n{out['reply_text']}")