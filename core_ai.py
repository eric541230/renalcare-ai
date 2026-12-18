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

load_dotenv()

# 自動備援模型清單（遇到 503 塞車時自動切換下一個）
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

# 初始化 Gemini 與 Supabase 客戶端
ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def call_gemini(contents, config=None):
    last_err = None
    for m in MODELS:
        try:
            return ai_client.models.generate_content(model=m, contents=contents, config=config)
        except Exception as e:
            last_err = e
            print(f"[備援提示] {m} 忙碌或不可用，自動切換下一個模型...")
    raise last_err


CLINICAL_GUIDELINES = """
【2026 iCatCare 貓慢性腎臟病(CKD)共識準則與 IRIS 標準摘要】
1. 低壓力照護 (Cat Friendly)：高齡腎貓對運輸與醫院環境極度敏感，應透過居家連續追蹤與獸醫遠距協同分流，減少非必要就醫緊迫。
2. IRIS 分級參考：Stage 2 (CREA 1.6-2.8 mg/dL, SDMA 18-25 ug/dL)，血磷控制目標應 < 4.6 mg/dL。
3. 營養與水分管理：維持穩定體重是關鍵；建議高含水腎臟處方濕糧或少量多餐溫熱食物，確保每日飲水達標（約 40-60 ml/kg）。
4. 紅旗警訊 (Red Flags)：體重較基準下降 >= 5%、連續 > 24 小時完全拒食、頻繁嘔吐、排尿困難/無尿、極度嗜睡或呼吸急促，必須立即聯繫獸醫評估。
5. 醫療界線：AI 僅提供照護趨勢整理與就醫分流參考，嚴禁進行醫療診斷、開立處方或建議調整藥物劑量。
"""


class LogExtraction(BaseModel):
    food_g: Optional[float] = None
    water_ml: Optional[float] = None
    weight_kg: Optional[float] = None
    is_anxious: bool = False
    summary_note: str = ""


class UnifiedCareResponse(BaseModel):
    has_care_log: bool = Field(
        description="若訊息包含本次食量、飲水、體重數值，或具體的排泄/嘔吐/精神/食慾等日常照護狀況回報，設為 true；若純屬一般照護提問、飲食諮詢或閒聊，設為 false。"
    )
    food_g: Optional[float] = Field(default=None, description="本次或今日攝食量（公克 g），無則 null")
    water_ml: Optional[float] = Field(default=None, description="本次或今日飲水量（毫升 ml），無則 null")
    weight_kg: Optional[float] = Field(default=None, description="本次測量體重（公斤 kg），無則 null")
    is_anxious: bool = Field(default=False, description="發訊者是否顯露焦慮、疲憊、擔心或自責情緒")
    summary_note: str = Field(default="", description="一句話精簡摘要本次訊息重點")
    reply_text: str = Field(
        description="直接回覆給飼主或保母的繁體中文自然對話內容，語氣溫暖親切、像有經驗的腎貓照護夥伴，不須僵硬條列系統欄位。"
    )


class BloodTestExtraction(BaseModel):
    test_date: str
    bun: Optional[float] = None
    crea: Optional[float] = None
    sdma: Optional[float] = None
    phosphorus: Optional[float] = None


# === 1. 確定性安全護欄（修正空值體重與連續 2 筆判斷，並支援重用已查詢資料）===
def check_red_flags(
    cat_id: int,
    raw_text: str = "",
    latest_weight: Optional[float] = None,
    cat_data: Optional[dict] = None,
    recent_logs_data: Optional[list] = None,
) -> dict:
    reasons = []
    urgent_keywords = ["吐血", "抽搐", "尿不出來", "一整天沒尿", "呼吸困難", "張口呼吸", "癱軟", "昏迷"]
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
        # 取得本次體重，若無則找最近一筆非空體重
        current_w = latest_weight
        if current_w is None:
            current_w = next((r["weight_kg"] for r in recent_logs if r.get("weight_kg") is not None), None)

        if current_w and cat.get("baseline_weight_kg"):
            drop_pct = (cat["baseline_weight_kg"] - current_w) / cat["baseline_weight_kg"] * 100
            if drop_pct >= 5.0:
                reasons.append(
                    f"體重較基準 ({cat['baseline_weight_kg']}kg) 下降 {drop_pct:.1f}%（達 5% 紅旗門檻）"
                )

        # 精準比對「最近 2 筆有效攝食量」是否皆低於目標 50%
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


# === 2. 單次呼叫引擎：提取寫庫 ＋ 自由 Gen AI 問答 ＋ 確定性紅旗護欄 ===
def handle_owner_message(
    cat_id: int,
    user_text: str,
    recorder_name: str = "飼主",
    recorder_role: str = "owner",
) -> dict:
    # 一次性預載毛孩檔案、近期紀錄與最新血檢，提供 AI 完整上下文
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
            .select("test_date, bun, crea, sdma, phosphorus")
            .eq("cat_id", cat_id)
            .order("test_date", desc=True)
            .limit(2)
            .execute()
            .data
        )
    except Exception:
        labs = []

    role_label = "代顧保母" if recorder_role == "sitter" else "飼主"

    unified_prompt = f"""
你是「RenalCare AI」，一位專業、溫暖且懂貓的高齡腎貓居家照護 AI 夥伴。
請在「單一次思考」中同時完成：(1) 判斷是否為照護紀錄並精準提取數值，(2) 生成自然、有溫度的繁體中文對話回覆。

【參考臨床準則】
{CLINICAL_GUIDELINES}

【毛孩檔案】
- 名字：{cat.get('name', '毛孩')}（{cat.get('age_years', '?')}歲，{cat.get('ckd_stage', 'CKD')}）
- 基準體重：{cat.get('baseline_weight_kg')} kg｜每日目標：食量 {cat.get('target_food_g')}g、飲水 {cat.get('target_water_ml')}ml
- 已累積照護紀錄：{total_logs} 筆

【最近 7 筆照護紀錄（新到舊）】
{json.dumps(recent_logs, ensure_ascii=False)}

【最新血檢數值】
{json.dumps(labs, ensure_ascii=False) if labs else "尚無血檢紀錄"}

【本次發訊資訊】
- 發訊者：{recorder_name}（角色：{role_label}）
- 訊息內容：{user_text}

【回覆風格與規則】
1. 像真人照護顧問自然對話，切忌生硬的罐頭報表語氣；篇幅控制在 120～250 字，適合手機 LINE 閱讀。
2. 若對方在回報食量／飲水／體重：自然確認已記下數據，若離今日目標還有缺口可溫柔提醒補水或少量多餐技巧。
3. 若對方在提問（例如飲食挑選、嘔吐觀察、血檢解讀或近期趨勢）：請直接結合上方「毛孩近期紀錄與最新血檢」給出具體實用的居家照護建議，並自然註明參考 2026 iCatCare 指南。
4. 若發訊者表現出焦慮、疲憊或自責（is_anxious=True）：先真誠同理安撫，肯定對方已細心累積 {total_logs} 次照護紀錄。
5. 若角色為「代顧保母」：以協助代顧的實務口吻提醒操作重點，以及哪些狀況需立刻回報主人。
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

    # 只要模型判定為紀錄，或有提取出任一數值，才寫入 Supabase（純提問不汙染 daily_logs）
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
        # 同步放進記憶體清單最前面，讓紅旗檢查免再查一次資料庫
        recent_logs = [new_row] + recent_logs

    # 執行確定性安全護欄（絕不依賴 LLM 自由發揮）
    guardrail = check_red_flags(
        cat_id=cat_id,
        raw_text=user_text,
        latest_weight=parsed.weight_kg,
        cat_data=cat,
        recent_logs_data=recent_logs,
    )

    final_reply = parsed.reply_text.strip()
    if guardrail["is_red_flag"]:
        final_reply = f"{guardrail['mandatory_warning']}\n\n{final_reply}"

    return {
        "logged": should_log,
        "extracted": {
            "food_g": parsed.food_g,
            "water_ml": parsed.water_ml,
            "weight_kg": parsed.weight_kg,
            "is_anxious": parsed.is_anxious,
            "summary_note": parsed.summary_note,
        },
        "guardrail": guardrail,
        "reply_text": final_reply,
    }


# === 3. 合作醫院端 SOAP 摘要（嚴格過濾 mood_note）===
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
        .select("test_date, bun, crea, sdma, phosphorus")
        .eq("cat_id", cat_id)
        .order("test_date", desc=True)
        .limit(3)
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
- O (Objective)：體重變化百分比、近 14 天平均攝食/飲水、最新血檢數值對比
- A (Assessment 風險分流提示)：標註是否觸發紅旗，提供「居家觀察 vs. 建議回診」之資訊整理（禁止越界下診斷）
- P (Plan 照護協同建議)：依據 2026 iCatCare 指南列出待與獸醫確認的照護重點

數據：{json.dumps(his_payload, ensure_ascii=False)}
"""
    res = call_gemini(contents=soap_prompt)
    return {"his_json": his_payload, "soap_markdown": res.text.strip()}


# === 4. 代顧保母端 SOP 生成 ===
def generate_sitter_sop(cat_id: int) -> str:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    prompt = f"""
請為臨時協助照顧高齡腎貓「{cat['name']}」({cat['age_years']}歲, {cat['ckd_stage']}) 的到府保母，生成一份簡明易懂的【低壓力代顧 SOP 清單】（Markdown 格式）：
- 每日目標：食量 {cat['target_food_g']}g、水分 {cat['target_water_ml']}ml
- 包含：餵食與補水技巧、低壓力互動原則、以及必須立刻通知飼主的紅旗狀況。
"""
    return call_gemini(contents=prompt).text.strip()

class UnifiedImageAnalysis(BaseModel):
    image_type: Literal["blood_test", "pet_food_label", "other"] = Field(
        description="圖片類型：血檢報告選 blood_test；貓罐頭/飼料營養標示或成分表選 pet_food_label；其餘皆選 other。"
    )
    # 血檢報告欄位（僅 blood_test 時填寫）
    test_date: Optional[str] = Field(default=None, description="檢驗日期，格式 YYYY-MM-DD；若圖片未標示填 null")
    bun: Optional[float] = Field(default=None, description="BUN / UREA 血中尿素氮數值（mg/dL）")
    crea: Optional[float] = Field(default=None, description="CREA / Creatinine 肌酸酐數值（mg/dL）")
    sdma: Optional[float] = Field(default=None, description="SDMA 數值（ug/dL）")
    phosphorus: Optional[float] = Field(default=None, description="PHOS / Phosphorus 血磷數值（mg/dL）")
    # 罐頭掃雷欄位（僅 pet_food_label 時填寫）
    product_name: Optional[str] = Field(default=None, description="辨識到的品牌或罐頭名稱")
    dry_matter_phosphorus_pct: Optional[float] = Field(default=None, description="換算後的乾物磷百分比（%），無法計算填 null")
    phosphorus_mg_per_100kcal: Optional[float] = Field(default=None, description="每 100 大卡磷含量（mg/100kcal），無法計算填 null")
    suitability_level: Optional[Literal["適合", "需留意", "不建議", "標示不足"]] = Field(
        default=None, description="對目前腎貓分級的適宜度評估"
    )
    reply_text: str = Field(
        description="直接回覆給飼主或保母的繁體中文分析結果，條理清楚、口吻溫暖實用（150～280字）。"
    )


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


# === 5. 多模態圖片自動分流：血檢 OCR 建檔 ＋ 罐頭低磷掃雷 ===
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
            .select("test_date, bun, crea, sdma, phosphorus")
            .eq("cat_id", cat_id)
            .order("test_date", desc=True)
            .limit(2)
            .execute()
            .data
        )
    except Exception:
        prev_labs = []

    today_tw = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    mime_type = _detect_image_mime(image_bytes)
    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

    vision_prompt = f"""
你是「RenalCare AI」高齡腎貓照護視覺助理。請先判斷這張圖片的類型，再依據對應規則輸出 JSON 與繁體中文回覆：

【參考準則】
{CLINICAL_GUIDELINES}

【毛孩檔案】
- 名字：{cat.get('name', '毛孩')}（{cat.get('age_years', '?')}歲，{cat.get('ckd_stage', 'CKD')}）
- 今日日期（台灣）：{today_tw}
- 歷史最新血檢紀錄（供對比）：{json.dumps(prev_labs, ensure_ascii=False) if prev_labs else "尚無紀錄"}

【分流處理規則】
1. 若為血檢報告（blood_test）：
   - 精準提取 test_date（YYYY-MM-DD）、BUN、CREA、SDMA、Phosphorus（PHOS/P）。若報告使用 mmol/L 或 umol/L，請換算為台灣常用單位 mg/dL 並於回覆中說明。
   - 在 reply_text 中清楚列出本次抓到的指標，並與上方「歷史最新血檢紀錄」白話對比變化趨勢（嚴禁自行下診斷或建議改藥）。
2. 若為貓罐頭／飼料營養標示（pet_food_label）：
   - 讀取水分（Moisture %）、磷（Phosphorus % 或 mg）與熱量（kcal/100g）。
   - 計算乾物磷比 = 磷(%) / (100 - 水分(%)) * 100；若有熱量再換算 mg/100kcal（一般腎貓理想約 < 250 mg/100kcal 或乾物磷 < 0.6%～0.8%，依分級調整）。
   - 在 reply_text 開頭明確給出燈號（🟢 適合 / 🟡 需留意 / 🔴 不建議 / ⚪ 標示不足），並附上簡單換算說明。若包裝上「完全沒有標示磷含量」，務必誠實告知「標示不足」，不可憑空猜測。
3. 若為其他照片（other）：
   - 親切簡短回應圖片內容，並提醒只要直接拍「血檢報告」或「罐頭背面營養標示」傳上來，就能自動建檔或幫算低磷指數。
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
    lab_alerts = []

    # 若辨識為血檢報告且至少有提取到 1 項有效數值，自動寫入 medical_records
    if parsed.image_type == "blood_test" and any(
        v is not None for v in (parsed.bun, parsed.crea, parsed.sdma, parsed.phosphorus)
    ):
        valid_date = (
            parsed.test_date
            if (parsed.test_date and re.match(r"^\d{4}-\d{2}-\d{2}$", parsed.test_date))
            else today_tw
        )
        supabase.table("medical_records").insert({
            "cat_id": cat_id,
            "test_date": valid_date,
            "bun": parsed.bun,
            "crea": parsed.crea,
            "sdma": parsed.sdma,
            "phosphorus": parsed.phosphorus,
        }).execute()
        saved_lab = True

        # 血檢確定性安全提醒（Python 邏輯硬性檢查）
        if parsed.phosphorus is not None and parsed.phosphorus >= 4.6:
            lab_alerts.append(f"血磷 {parsed.phosphorus} mg/dL（高於 Stage 2 控制目標 4.6 mg/dL）")
        if parsed.crea is not None and parsed.crea >= 2.9:
            lab_alerts.append(f"肌酸酐 CREA {parsed.crea} mg/dL（已達 IRIS Stage 3 以上區間）")
        if parsed.sdma is not None and parsed.sdma >= 26:
            lab_alerts.append(f"SDMA {parsed.sdma} ug/dL（顯著偏高）")

    final_reply = parsed.reply_text.strip()
    if saved_lab:
        final_reply = f"🩸 已自動辨識並同步建檔至「{cat.get('name', '毛孩')}」的雲端血檢紀錄！\n\n{final_reply}"
    if lab_alerts:
        alert_banner = (
            "⚠️ 【血檢指標提醒】偵測到需與獸醫確認之數值："
            + "；".join(lab_alerts)
            + "。建議攜帶報告與主治醫師討論後續飲食或降磷照護計畫。"
        )
        final_reply = f"{alert_banner}\n\n{final_reply}"

    return {
        "image_type": parsed.image_type,
        "saved_lab": saved_lab,
        "extracted": parsed.model_dump(),
        "reply_text": final_reply,
    }

if __name__ == "__main__":
    print("=== 測試 1：飼主焦慮訊息 ＋ 紅旗檢查 ===")
    out = handle_owner_message(1, "今天下班好累，咪醬只吃 55g 體重掉到 3.95kg，我覺得自己照顧得好差...")
    print(f"是否寫入資料庫：{out['logged']}\n{out['reply_text']}")
    print("\n=== 測試 2：純照護提問（不寫庫） ===")
    out2 = handle_owner_message(1, "咪醬最近血磷狀況怎麼樣？平常騙水有什麼好方法嗎？")
    print(f"是否寫入資料庫：{out2['logged']}\n{out2['reply_text']}")