import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from core_ai import (
    supabase,
    check_red_flags,
    handle_owner_message,
    generate_vet_soap,
    generate_sitter_sop,
)

st.set_page_config(
    page_title="RenalCare AI｜高齡腎貓跨系統協同照護平台",
    page_icon="🐾",
    layout="wide",
)


def parse_extra_metrics(val) -> dict:
    """安全解析 Supabase JSONB extra_metrics 欄位"""
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            return json.loads(val)
        except Exception:
            return {}
    return {}


def parse_iso_date(val) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def build_google_calendar_url(cat: dict) -> str:
    """免登入生成 Google 行事曆一鍵新增連結"""
    f_date = parse_iso_date(cat.get("next_followup_date"))
    if not f_date:
        return ""
    ymd = f_date.strftime("%Y%m%d")
    title = f"🐾 {cat.get('name', '毛孩')} 腎臟回診追蹤（RenalCare AI）"
    vet_name = (cat.get("vet_name") or "").strip()
    vet_addr = (cat.get("vet_address") or "").strip()
    vet_phone = (cat.get("vet_phone") or "").strip()
    location = " ".join(x for x in (vet_name, vet_addr) if x)
    details_lines = [
        f"毛孩：{cat.get('name', '毛孩')}（{cat.get('ckd_stage', 'CKD')}）",
        f"主治醫院：{vet_name or '未指定'} {('(' + vet_phone + ')') if vet_phone else ''}".strip(),
        f"診後醫囑與複查重點：\n{(cat.get('vet_care_plan') or '攜帶 RenalCare AI 30 秒 SOAP 報告回診追蹤').strip()}",
    ]
    details = "\n".join(details_lines)
    return (
        "https://calendar.google.com/calendar/render?action=TEMPLATE"
        f"&text={quote(title)}"
        f"&dates={ymd}T100000/{ymd}T110000"
        "&ctz=Asia/Taipei"
        f"&details={quote(details)}"
        f"&location={quote(location)}"
    )


def load_all_cats() -> list[dict]:
    res = supabase.table("cats").select("*").order("id", desc=False).execute()
    return res.data or []


def resolve_handoff_token(token: str) -> tuple[int | None, str | None]:
    if not token:
        return None, None
    try:
        res = (
            supabase.table("handoff_tokens")
            .select("cat_id, target_role")
            .eq("token", token)
            .single()
            .execute()
        )
        if res.data:
            return res.data.get("cat_id"), res.data.get("target_role")
    except Exception:
        pass
    return None, None


# === 讀取網址參數（支援 ?cat_id=&role= 或 ?token=）===
qp = st.query_params
token_cat_id, token_role = resolve_handoff_token(qp.get("token", ""))
url_cat_id = token_cat_id or (int(qp["cat_id"]) if str(qp.get("cat_id", "")).isdigit() else None)
url_role = token_role or qp.get("role", "")

cats = load_all_cats()

# === 側邊欄：多貓切換、角色切換、新增與編輯毛孩資料 ===
with st.sidebar:
    st.title("🐾 RenalCare AI")
    st.caption("高齡腎貓低壓力・跨系統共病協同照護")

    if not cats:
        st.warning("目前資料庫尚無毛孩檔案，請先在下方新增第一隻毛孩。")
        selected_cat = None
    else:
        cat_map = {c["id"]: c for c in cats}
        cat_ids = list(cat_map.keys())

        default_cat_id = next((c["id"] for c in cats if c.get("is_active")), cat_ids[0])
        if url_cat_id in cat_map:
            default_cat_id = url_cat_id

        selected_cat_id = st.selectbox(
            "🐱 選擇檢視毛孩",
            options=cat_ids,
            index=cat_ids.index(default_cat_id),
            format_func=lambda cid: (
                f"{'🟢 ' if cat_map[cid].get('is_active') else ''}"
                f"{cat_map[cid]['name']} ({cat_map[cid].get('ckd_stage', 'CKD')})"
            ),
        )
        selected_cat = cat_map[selected_cat_id]

        if not selected_cat.get("is_active"):
            if st.button("📌 設為 LINE 預設紀錄對象", use_container_width=True):
                supabase.table("cats").update({"is_active": False}).neq("id", 0).execute()
                supabase.table("cats").update({"is_active": True}).eq("id", selected_cat_id).execute()
                st.success(f"已將「{selected_cat['name']}」設為 LINE 預設紀錄對象！")
                st.rerun()
        else:
            st.caption("🟢 此毛孩目前為 LINE Bot 預設紀錄對象")

    st.divider()

    role_options = ["飼主端（完整趨勢與營養）", "合作醫院端（30秒 SOAP 與醫囑）", "代顧保母端（低壓力 SOP）"]
    role_default_idx = 0
    if url_role == "vet":
        role_default_idx = 1
    elif url_role == "sitter":
        role_default_idx = 2

    view_role = st.radio("👁️ 檢視視角", role_options, index=role_default_idx)

    st.divider()

    # --- 新增毛孩檔案 ---
    with st.expander("➕ 新增毛孩檔案"):
        with st.form("add_cat_form", clear_on_submit=True):
            new_name = st.text_input("毛孩姓名 *", placeholder="例如：橘子")
            new_age = st.number_input("年齡（歲）", min_value=1, max_value=30, value=12, step=1)
            new_stage = st.selectbox(
                "IRIS CKD 分級 / 狀態",
                ["IRIS Stage 1", "IRIS Stage 2", "IRIS Stage 3", "IRIS Stage 4", "預防追蹤／健康高齡"],
                index=1,
            )
            new_base_w = st.number_input("基準體重（kg）", min_value=1.0, max_value=15.0, value=4.0, step=0.05)
            new_food = st.number_input("每日目標食量（g）", min_value=20, max_value=500, value=120, step=5)
            new_water = st.number_input("每日目標飲水（ml）", min_value=30, max_value=600, value=180, step=10)
            new_vet_name = st.text_input("主治動物醫院名稱（選填）", placeholder="例如：安心貓專科動物醫院")
            new_vet_phone = st.text_input("主治醫院電話（選填）", placeholder="例如：02-2960-1234")
            new_notes = st.text_area("共病與照護備註", placeholder="例如：輕微貧血追蹤中、牙齦偶爾紅腫、只吃溫熱泥狀罐")
            set_active_now = st.checkbox("新增後立即設為 LINE 預設對象", value=True)
            submitted_add = st.form_submit_button("💾 建立毛孩檔案", use_container_width=True)

            if submitted_add:
                if not new_name.strip():
                    st.error("請輸入毛孩姓名！")
                else:
                    existing_owner = next((c.get("owner_line_id") for c in cats if c.get("owner_line_id")), None)
                    if set_active_now:
                        supabase.table("cats").update({"is_active": False}).neq("id", 0).execute()
                    supabase.table("cats").insert({
                        "name": new_name.strip(),
                        "age_years": int(new_age),
                        "ckd_stage": new_stage,
                        "baseline_weight_kg": round(float(new_base_w), 2),
                        "target_food_g": int(new_food),
                        "target_water_ml": int(new_water),
                        "vet_name": new_vet_name.strip(),
                        "vet_phone": new_vet_phone.strip(),
                        "notes": new_notes.strip(),
                        "is_active": bool(set_active_now),
                        "owner_line_id": existing_owner,
                    }).execute()
                    st.success(f"🎉 已成功建立「{new_name.strip()}」的照護檔案！")
                    st.rerun()

    # --- 編輯目前毛孩資料 ---
    if selected_cat:
        with st.expander(f"✏️ 編輯「{selected_cat['name']}」資料"):
            stage_choices = ["IRIS Stage 1", "IRIS Stage 2", "IRIS Stage 3", "IRIS Stage 4", "預防追蹤／健康高齡"]
            curr_stage = selected_cat.get("ckd_stage", "IRIS Stage 2")
            if curr_stage not in stage_choices:
                stage_choices.append(curr_stage)

            with st.form("edit_cat_form"):
                ed_name = st.text_input("毛孩姓名", value=selected_cat.get("name", ""))
                ed_age = st.number_input("年齡（歲）", min_value=1, max_value=30, value=int(selected_cat.get("age_years") or 10), step=1)
                ed_stage = st.selectbox("IRIS CKD 分級 / 狀態", stage_choices, index=stage_choices.index(curr_stage))
                ed_base_w = st.number_input(
                    "基準體重（kg）",
                    min_value=1.0,
                    max_value=15.0,
                    value=float(selected_cat.get("baseline_weight_kg") or 4.0),
                    step=0.05,
                )
                ed_food = st.number_input("每日目標食量（g）", min_value=20, max_value=500, value=int(selected_cat.get("target_food_g") or 120), step=5)
                ed_water = st.number_input("每日目標飲水（ml）", min_value=30, max_value=600, value=int(selected_cat.get("target_water_ml") or 180), step=10)
                ed_vet_name = st.text_input("主治動物醫院名稱", value=selected_cat.get("vet_name") or "")
                ed_vet_phone = st.text_input("主治醫院電話", value=selected_cat.get("vet_phone") or "")
                ed_vet_addr = st.text_input("主治醫院地址", value=selected_cat.get("vet_address") or "")
                ed_notes = st.text_area("共病與照護備註", value=selected_cat.get("notes") or "")
                submitted_edit = st.form_submit_button("✅ 儲存變更", use_container_width=True)

                if submitted_edit and ed_name.strip():
                    supabase.table("cats").update({
                        "name": ed_name.strip(),
                        "age_years": int(ed_age),
                        "ckd_stage": ed_stage,
                        "baseline_weight_kg": round(float(ed_base_w), 2),
                        "target_food_g": int(ed_food),
                        "target_water_ml": int(ed_water),
                        "vet_name": ed_vet_name.strip(),
                        "vet_phone": ed_vet_phone.strip(),
                        "vet_address": ed_vet_addr.strip(),
                        "notes": ed_notes.strip(),
                    }).eq("id", selected_cat["id"]).execute()
                    st.success("已更新毛孩檔案！")
                    st.rerun()

if not selected_cat:
    st.stop()

# === 載入目前毛孩的日誌、血檢與確定性紅旗 ===
cat_id = selected_cat["id"]
logs_raw = (
    supabase.table("daily_logs")
    .select("*")
    .eq("cat_id", cat_id)
    .order("timestamp", desc=True)
    .limit(60)
    .execute()
    .data
    or []
)
labs_raw = (
    supabase.table("medical_records")
    .select("*")
    .eq("cat_id", cat_id)
    .order("test_date", desc=True)
    .limit(20)
    .execute()
    .data
    or []
)

guardrail = check_red_flags(cat_id, cat_data=selected_cat, recent_logs_data=logs_raw)

logs_df = pd.DataFrame(logs_raw)
if not logs_df.empty:
    logs_df["timestamp"] = pd.to_datetime(logs_df["timestamp"], utc=True, errors="coerce").dt.tz_convert("Asia/Taipei")
    for col in ("food_g", "water_ml", "weight_kg"):
        logs_df[col] = pd.to_numeric(logs_df[col], errors="coerce")

lab_rows = []
for row in labs_raw:
    extra = parse_extra_metrics(row.get("extra_metrics"))
    lab_rows.append({
        "檢驗日期": row.get("test_date"),
        "報告類型": row.get("panel_type") or "renal",
        "BUN (mg/dL)": row.get("bun"),
        "CREA (mg/dL)": row.get("crea"),
        "SDMA (ug/dL)": row.get("sdma"),
        "血磷 PHOS (mg/dL)": row.get("phosphorus"),
        "血容比 HCT (%)": extra.get("hct_pct"),
        "血紅素 HGB (g/dL)": extra.get("hgb_g_dl"),
        "白血球 WBC": extra.get("wbc_k_ul"),
        "發炎 fSAA": extra.get("fsaa_ug_ml"),
        "血鉀 K+ (mEq/L)": extra.get("potassium_meq_l"),
        "肝指數 ALT (U/L)": extra.get("alt_u_l"),
    })
labs_df = pd.DataFrame(lab_rows)
if not labs_df.empty:
    for col in labs_df.columns[2:]:
        labs_df[col] = pd.to_numeric(labs_df[col], errors="coerce")

valid_weights = logs_df["weight_kg"].dropna() if not logs_df.empty else pd.Series(dtype=float)
latest_w = float(valid_weights.iloc[0]) if not valid_weights.empty else None
base_w = float(selected_cat.get("baseline_weight_kg") or 4.0)
calc_weight = latest_w if latest_w is not None else base_w
vet_care_plan = (selected_cat.get("vet_care_plan") or "").strip()
followup_date = parse_iso_date(selected_cat.get("next_followup_date"))
today_tw = datetime.now(timezone(timedelta(hours=8))).date()
gcal_url = build_google_calendar_url(selected_cat)

# === 頁面頂部摘要、主治醫院、回診倒數與安全護欄 ===
st.title(f"🐾 {selected_cat['name']}｜跨系統照護儀表板")
st.markdown(
    f"**年齡**：{selected_cat.get('age_years', '?')} 歲 ｜ "
    f"**分級**：{selected_cat.get('ckd_stage', 'CKD')} ｜ "
    f"**基準體重**：{base_w:.2f} kg ｜ "
    f"**每日目標**：食量 {selected_cat.get('target_food_g', '-')}g / 飲水 {selected_cat.get('target_water_ml', '-')}ml"
)

# 主治醫院與定時回診橫幅
vet_name = (selected_cat.get("vet_name") or "").strip()
vet_phone = (selected_cat.get("vet_phone") or "").strip()
if vet_name or followup_date:
    h_col1, h_col2 = st.columns([3, 1])
    with h_col1:
        info_parts = []
        if vet_name:
            info_parts.append(f"🏥 **主治動物醫院**：{vet_name}" + (f"（📞 {vet_phone}）" if vet_phone else ""))
        if followup_date:
            days_left = (followup_date - today_tw).days
            if days_left > 0:
                status_tag = f"還有 **{days_left} 天**"
            elif days_left == 0:
                status_tag = "**就是今天！**"
            else:
                status_tag = f"已逾期 **{abs(days_left)} 天**"
            info_parts.append(f"📅 **下次建議回診日**：{followup_date.isoformat()}（{status_tag}）")
        st.info(" ｜ ".join(info_parts))
    with h_col2:
        if gcal_url:
            st.link_button("📅 加入 Google 行事曆", gcal_url, use_container_width=True)

if vet_care_plan:
    st.info(f"📋 **主治獸醫最新診後醫囑與營養計畫**：\n\n{vet_care_plan}")
if selected_cat.get("notes"):
    st.caption(f"📝 共病／照護備註：{selected_cat['notes']}")

if guardrail["is_red_flag"]:
    st.error(guardrail["mandatory_warning"])
else:
    st.success("✅ 目前確定性安全護欄狀態正常（未觸發體重驟降或連續拒食紅旗）")

# ==============================================================================
# 視角 1：飼主端（完整趨勢、共病血檢、乾濕混餵精準營養試算、快速紀錄）
# ==============================================================================
if view_role == role_options[0]:
    valid_foods = logs_df["food_g"].dropna().head(7) if not logs_df.empty else pd.Series(dtype=float)
    valid_waters = logs_df["water_ml"].dropna().head(7) if not logs_df.empty else pd.Series(dtype=float)
    w_delta = f"{(latest_w - base_w) / base_w * 100:+.1f}% vs 基準" if latest_w is not None else None

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("⚖️ 最新體重", f"{latest_w:.2f} kg" if latest_w is not None else "尚無紀錄", w_delta)
    c2.metric("🥣 近 7 筆平均食量", f"{valid_foods.mean():.0f} g" if not valid_foods.empty else "尚無紀錄")
    c3.metric("💧 近 7 筆平均飲水", f"{valid_waters.mean():.0f} ml" if not valid_waters.empty else "尚無紀錄")
    c4.metric("📋 累積照護紀錄", f"{len(logs_raw)} 次")

    st.divider()

    # --- 精準營養：乾濕混餵（Mixed Feeding）熱量與補水試算器 ---
    st.subheader("🥣 精準營養：乾濕混餵（Mixed Feeding）熱量與補水試算器")
    st.caption("依據 2026 iCatCare 腎貓營養照護原則，以「乾糧穩熱量 × 濕糧補水分與適口性」即時試算每日份量（僅供居家規劃，處方調整請與獸醫確認）。")

    n_col1, n_col2 = st.columns([1.15, 1])
    with n_col1:
        factor_map = {
            "高齡室內／偏靜（1.0 × RER）": 1.0,
            "一般成貓維持（1.2 × RER）": 1.2,
            "偏瘦／肌少症增重支持（1.3 × RER）": 1.3,
            "過重／減重控制（0.8 × RER）": 0.8,
        }
        sel_factor_label = st.selectbox(
            "體態與活動係數（MER）",
            list(factor_map.keys()),
            index=1,
            key=f"mer_factor_{cat_id}",
        )
        mer_factor = factor_map[sel_factor_label]

        wet_pouches = st.slider(
            "每日搭配腎臟處方濕糧餐包數（每包約 85g / 含水 80%）",
            min_value=0.0,
            max_value=3.0,
            value=1.5,
            step=0.5,
            key=f"wet_pouches_{cat_id}",
        )
        dry_style = st.radio(
            "搭配乾糧熱量密度參考",
            ["標準腎臟處方乾糧（約 395 kcal/100g）", "高熱量夾心／挑嘴型乾糧（約 410 kcal/100g）"],
            horizontal=True,
            key=f"dry_style_{cat_id}",
        )
        dry_kcal_per_100g = 410.0 if "410" in dry_style else 395.0
        wet_kcal_per_pouch = 75.0

        rer_kcal = 70.0 * (calc_weight ** 0.75)
        mer_kcal = rer_kcal * mer_factor
        wet_g = wet_pouches * 85.0
        wet_kcal = wet_pouches * wet_kcal_per_pouch
        wet_water_ml = wet_g * 0.80

        remaining_kcal = max(0.0, mer_kcal - wet_kcal)
        dry_g = remaining_kcal / (dry_kcal_per_100g / 100.0)
        total_food_g = int(round(wet_g + dry_g))

        daily_water_target_ml = int(round(calc_weight * 50.0))
        extra_water_needed_ml = max(0, int(round(daily_water_target_ml - wet_water_ml)))
        water_covered_pct = min(100.0, (wet_water_ml / daily_water_target_ml * 100.0) if daily_water_target_ml else 0.0)

        m1, m2, m3 = st.columns(3)
        m1.metric("🔥 每日目標熱量", f"{mer_kcal:.0f} kcal", f"依 {calc_weight:.2f}kg 計算")
        m2.metric("🍲 建議混餵份量", f"濕 {wet_g:.0f}g + 乾 {dry_g:.0f}g", f"總計約 {total_food_g}g")
        m3.metric(
            "💧 濕糧隱形補水",
            f"{wet_water_ml:.0f} ml",
            f"已達標 {water_covered_pct:.0f}%，額外僅需喝 {extra_water_needed_ml} ml",
        )

        if st.button("💾 套用此乾濕混餵方案至每日目標", key=f"apply_mix_{cat_id}"):
            supabase.table("cats").update({
                "target_food_g": total_food_g,
                "target_water_ml": daily_water_target_ml,
            }).eq("id", cat_id).execute()
            st.success(f"已更新「{selected_cat['name']}」每日目標為：總食量 {total_food_g}g、總水分 {daily_water_target_ml}ml！")
            st.rerun()

    with n_col2:
        fig_hyd = go.Figure(data=[
            go.Bar(name="濕糧自帶隱形水分 (ml)", x=["每日水分組成"], y=[round(wet_water_ml)], marker_color="#2E7D32"),
            go.Bar(name="需額外主動飲水 (ml)", x=["每日水分組成"], y=[extra_water_needed_ml], marker_color="#90CAF9"),
        ])
        fig_hyd.update_layout(
            barmode="stack",
            title=f"每日水分目標拆解（總目標 {daily_water_target_ml} ml）",
            height=300,
            margin=dict(l=20, r=20, t=45, b=20),
            legend=dict(orientation="h", yanchor="bottom", y=-0.25),
        )
        st.plotly_chart(fig_hyd, use_container_width=True)

    st.divider()

    # 日常飲食與體重趨勢圖
    st.subheader("📈 日常體重與飲食飲水趨勢")
    if logs_df.empty:
        st.info("尚無日常紀錄，可透過 LINE Bot 或下方輸入框開始記錄。")
    else:
        chart_df = logs_df.sort_values("timestamp")
        col_w, col_fw = st.columns(2)

        with col_w:
            w_df = chart_df.dropna(subset=["weight_kg"])
            if not w_df.empty:
                fig_w = px.line(w_df, x="timestamp", y="weight_kg", markers=True, title="體重變化（含 5% 紅旗警戒線）")
                fig_w.add_hline(y=base_w, line_dash="dot", annotation_text=f"基準 {base_w:.2f}kg")
                fig_w.add_hline(
                    y=round(base_w * 0.95, 2),
                    line_dash="dash",
                    line_color="red",
                    annotation_text=f"5% 紅旗 ({base_w * 0.95:.2f}kg)",
                )
                st.plotly_chart(fig_w, use_container_width=True)
            else:
                st.info("目前尚未有體重數據可繪圖。")

        with col_fw:
            fw_df = chart_df.dropna(subset=["food_g", "water_ml"], how="all")
            if not fw_df.empty:
                fig_fw = go.Figure()
                fig_fw.add_trace(go.Bar(x=fw_df["timestamp"], y=fw_df["food_g"], name="攝食量 (g)"))
                fig_fw.add_trace(go.Scatter(x=fw_df["timestamp"], y=fw_df["water_ml"], mode="lines+markers", name="飲水量 (ml)"))
                fig_fw.update_layout(title="攝食量與飲水量追蹤", barmode="group")
                st.plotly_chart(fig_fw, use_container_width=True)
            else:
                st.info("目前尚未有食量或飲水數據可繪圖。")

    st.divider()

    # 跨系統全套血檢與共病指標
    st.subheader("🩸 全套血檢與共病指標追蹤（腎臟・貧血・發炎・電解質）")
    if labs_df.empty:
        st.info("尚無血檢紀錄。直接用 LINE 拍下動物醫院血檢單傳給機器人，就會自動 OCR 建檔並顯示在這裡！")
    else:
        latest_lab = labs_df.iloc[0]
        k1, k2, k3, k4, k5, k6 = st.columns(6)

        def fmt_lab(val, unit=""):
            return f"{val:.2f}{unit}" if pd.notna(val) else "—"

        k1.metric("CREA", fmt_lab(latest_lab["CREA (mg/dL)"], " mg/dL"))
        k2.metric("血磷 PHOS", fmt_lab(latest_lab["血磷 PHOS (mg/dL)"], " mg/dL"))
        k3.metric("SDMA", fmt_lab(latest_lab["SDMA (ug/dL)"], " ug/dL"))
        k4.metric("貧血 HCT", fmt_lab(latest_lab["血容比 HCT (%)"], "%"))
        k5.metric("發炎 WBC", fmt_lab(latest_lab["白血球 WBC"]))
        k6.metric("血鉀 K+", fmt_lab(latest_lab["血鉀 K+ (mEq/L)"]))

        tab_renal, tab_comorbid, tab_table = st.tabs([
            "🫘 腎臟指數趨勢",
            "🩺 貧血／發炎／血鉀趨勢",
            "📄 完整血檢明細表",
        ])
        labs_asc = labs_df.sort_values("檢驗日期")

        with tab_renal:
            renal_cols = ["BUN (mg/dL)", "CREA (mg/dL)", "SDMA (ug/dL)", "血磷 PHOS (mg/dL)"]
            r_melt = labs_asc.melt(id_vars=["檢驗日期"], value_vars=renal_cols, var_name="指標", value_name="數值").dropna()
            if not r_melt.empty:
                fig_r = px.line(r_melt, x="檢驗日期", y="數值", color="指標", markers=True, title="腎臟核心指標變化")
                st.plotly_chart(fig_r, use_container_width=True)
            else:
                st.info("尚無腎臟指數數值。")

        with tab_comorbid:
            co_cols = ["血容比 HCT (%)", "血紅素 HGB (g/dL)", "白血球 WBC", "發炎 fSAA", "血鉀 K+ (mEq/L)", "肝指數 ALT (U/L)"]
            c_melt = labs_asc.melt(id_vars=["檢驗日期"], value_vars=co_cols, var_name="指標", value_name="數值").dropna()
            if not c_melt.empty:
                fig_c = px.line(c_melt, x="檢驗日期", y="數值", color="指標", markers=True, title="共病指標變化（貧血 / 發炎 / 電解質 / 肝指數）")
                st.plotly_chart(fig_c, use_container_width=True)
            else:
                st.info("尚未有貧血（HCT）、發炎（WBC/fSAA）或血鉀紀錄。下次在 LINE 上傳血球 CBC 或生化全套報告就會自動繪製！")

        with tab_table:
            st.dataframe(labs_df, use_container_width=True, hide_index=True)

    st.divider()

    # 網頁端快速對話與紀錄
    st.subheader("💬 快速輸入照護紀錄或 AI 諮詢")
    with st.form("web_log_form", clear_on_submit=True):
        web_msg = st.text_input("輸入今日飲食、體重或照護疑問", placeholder="例如：晚餐吃 85g 喝水 130ml，牙齦看起來粉粉的")
        send_web = st.form_submit_button("送出給 RenalCare AI")
        if send_web and web_msg.strip():
            with st.spinner("AI 正在分析並同步雲端..."):
                out = handle_owner_message(cat_id=cat_id, user_text=web_msg.strip(), recorder_name="網頁飼主", recorder_role="owner")
            st.success(out["reply_text"])
            if out.get("logged"):
                st.rerun()

    st.subheader("🗂️ 最近照護紀錄明細（含牙齦與體態觀察）")
    if not logs_df.empty:
        disp = logs_df[["timestamp", "recorder_name", "recorder_role", "food_g", "water_ml", "weight_kg", "mood_note"]].copy()
        disp["timestamp"] = disp["timestamp"].dt.strftime("%Y-%m-%d %H:%M")
        disp.columns = ["時間", "紀錄者", "角色", "食量(g)", "飲水(ml)", "體重(kg)", "備註與影像觀察"]
        st.dataframe(disp.head(20), use_container_width=True, hide_index=True)

# ==============================================================================
# 視角 2：合作醫院端（30 秒 SOAP ＋ 診後醫囑、主治醫院電話與定時回診排程）
# ==============================================================================
elif view_role == role_options[1]:
    st.subheader("🏥 合作醫院端：30 秒一頁式 SOAP 協同摘要")
    st.caption("🔒 隱私保護模式已啟用：本視角嚴格過濾飼主私人情緒文字（mood_note），僅呈現客觀數據與共病趨勢。")

    if st.button("✨ 即時生成最新 SOAP 摘要（整合腎臟＋貧血＋發炎）", type="primary"):
        with st.spinner("正在彙整近 14 日居家數據與全套血檢..."):
            soap_res = generate_vet_soap(cat_id)
            st.session_state[f"soap_{cat_id}"] = soap_res

    if f"soap_{cat_id}" in st.session_state:
        st.markdown(st.session_state[f"soap_{cat_id}"]["soap_markdown"])
        with st.expander("📦 檢視標準化 HIS JSON 交換封包"):
            st.json(st.session_state[f"soap_{cat_id}"]["his_json"])

    st.divider()

    # --- 獸醫診後醫囑、主治醫院聯絡資訊與定時回診排程 ---
    st.subheader("📝 診後照護醫囑、主治醫院與定時回診同步（Vet-to-Home Handoff）")
    st.caption("儲存後即時同步至飼主儀表板、LINE「查看醫囑」卡片、一鍵撥號緊急聯絡、Google 行事曆與回診前自動推播。")

    diet_strategies = [
        "早期腎臟支持配方（適度控磷＋高適口性）",
        "標準腎臟處方乾濕混餵（乾糧穩熱量＋濕糧餐包補水）",
        "高香氣／高熱量雙質地輪替（針對挑食、食慾不振或 BCS 偏瘦）",
        "溫熱泥狀處方濕糧（針對牙齦紅腫、口炎或口腔敏感）",
        "客製化醫囑（詳見下方追蹤說明）",
    ]

    with st.form(f"vet_handoff_form_{cat_id}"):
        h1, h2, h3 = st.columns([1.3, 1, 1.5])
        f_vet_name = h1.text_input("主治動物醫院名稱", value=selected_cat.get("vet_name") or "", placeholder="例如：安心貓專科動物醫院")
        f_vet_phone = h2.text_input("醫院聯絡電話（供 LINE 一鍵撥號）", value=selected_cat.get("vet_phone") or "", placeholder="例如：02-2960-1234")
        f_vet_addr = h3.text_input("醫院地址（同步至行事曆地點）", value=selected_cat.get("vet_address") or "", placeholder="例如：新北市板橋區文化路一段...")

        v_col1, v_col2, v_col3 = st.columns([2, 1, 1])
        sel_diet_strategy = v_col1.selectbox("建議營養質地與飲食策略", diet_strategies)
        vet_target_food = v_col2.number_input(
            "每日建議總食量（g）",
            min_value=20,
            max_value=500,
            value=int(selected_cat.get("target_food_g") or 120),
            step=5,
        )
        vet_target_water = v_col3.number_input(
            "每日建議總水分（ml）",
            min_value=30,
            max_value=600,
            value=int(selected_cat.get("target_water_ml") or 180),
            step=10,
        )

        d_col1, d_col2 = st.columns([1, 2])
        enable_followup = d_col1.checkbox("設定下次建議回診日期", value=(followup_date is not None))
        default_next_date = followup_date or (today_tw + timedelta(days=14))
        next_f_date = d_col2.date_input("下次建議回診日（回診前 3 天與當天將自動 LINE 推播提醒）", value=default_next_date)

        vet_followup_note = st.text_area(
            "診後照護重點與複查項目",
            value=vet_care_plan,
            placeholder="例如：建議每日 1.5 包腎處方濕糧搭配 25g 乾糧；回診複查血磷與 HCT；若連續 24 小時拒食請立即致電本院。",
            height=95,
        )
        save_vet_plan = st.form_submit_button("🚀 同步醫囑、聯絡電話與回診排程", type="primary", use_container_width=True)

        if save_vet_plan:
            combined_plan = (
                f"【營養策略】{sel_diet_strategy}（每日目標：食量 {vet_target_food}g／水分 {vet_target_water}ml）\n"
                f"【醫師追蹤指示】{vet_followup_note.strip() or '依 2026 iCatCare 低壓力原則持續居家觀察，定期回診追蹤血檢。'}"
            )
            supabase.table("cats").update({
                "vet_name": f_vet_name.strip(),
                "vet_phone": f_vet_phone.strip(),
                "vet_address": f_vet_addr.strip(),
                "next_followup_date": next_f_date.isoformat() if enable_followup else None,
                "target_food_g": int(vet_target_food),
                "target_water_ml": int(vet_target_water),
                "vet_care_plan": combined_plan,
            }).eq("id", cat_id).execute()
            st.session_state.pop(f"sop_{cat_id}", None)
            st.success(f"✅ 已將最新醫囑、醫院直撥資訊與回診日同步至「{selected_cat['name']}」的雲端檔案與 LINE Bot！")
            st.rerun()

    st.divider()
    st.subheader("🩸 歷史血檢數據總表")
    if not labs_df.empty:
        st.dataframe(labs_df, use_container_width=True, hide_index=True)
    else:
        st.info("尚無血檢紀錄。")

    st.subheader("📊 近 14 日客觀飲食與體重紀錄")
    if not logs_df.empty:
        vet_df = logs_df[["timestamp", "recorder_role", "food_g", "water_ml", "weight_kg"]].head(14).copy()
        vet_df["timestamp"] = vet_df["timestamp"].dt.strftime("%Y-%m-%d %H:%M")
        vet_df.columns = ["時間", "紀錄角色", "食量(g)", "飲水(ml)", "體重(kg)"]
        st.dataframe(vet_df, use_container_width=True, hide_index=True)

# ==============================================================================
# 視角 3：代顧保母端（低壓力 SOP ＋ 醫師醫囑同步）
# ==============================================================================
else:
    st.subheader("🤝 代顧保母端：低壓力照護 SOP 與醫囑交接")
    st.info("💡 使用提醒：請直接用您的 LINE 傳送飲食回報、牙齦或體態照片給官方帳號。正常吃喝會靜默建檔，若偵測到異常系統將自動推播通知主人。")

    if st.button("📋 依最新醫囑生成代顧 SOP 清單", type="primary"):
        with st.spinner("正在依據最新毛孩檔案與獸醫醫囑生成低壓力代顧清單..."):
            st.session_state[f"sop_{cat_id}"] = generate_sitter_sop(cat_id)

    if f"sop_{cat_id}" in st.session_state:
        st.markdown(st.session_state[f"sop_{cat_id}"])

    st.divider()
    st.subheader("🗂️ 近期客觀餵食紀錄（交接參考）")
    if not logs_df.empty:
        sit_df = logs_df[["timestamp", "recorder_name", "food_g", "water_ml", "weight_kg"]].head(10).copy()
        sit_df["timestamp"] = sit_df["timestamp"].dt.strftime("%Y-%m-%d %H:%M")
        sit_df.columns = ["時間", "紀錄者", "食量(g)", "飲水(ml)", "體重(kg)"]
        st.dataframe(sit_df, use_container_width=True, hide_index=True)