import json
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


# === 讀取網址參數（支援 LINE 按鈕帶入 ?cat_id= 或醫院/保母分享 ?token= / ?role=）===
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

        # 預設選取順序：網址指定 > 資料庫啟用中 (is_active) > 第一隻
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

        # 一鍵同步為 LINE 預設紀錄對象
        if not selected_cat.get("is_active"):
            if st.button("📌 設為 LINE 預設紀錄對象", use_container_width=True):
                supabase.table("cats").update({"is_active": False}).neq("id", 0).execute()
                supabase.table("cats").update({"is_active": True}).eq("id", selected_cat_id).execute()
                st.success(f"已將「{selected_cat['name']}」設為 LINE 預設紀錄對象！")
                st.rerun()
        else:
            st.caption("🟢 此毛孩目前為 LINE Bot 預設紀錄對象")

    st.divider()

    role_options = ["飼主端（完整趨勢與共病）", "合作醫院端（30秒 SOAP）", "代顧保母端（低壓力 SOP）"]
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
            new_notes = st.text_area("共病與照護備註", placeholder="例如：輕微貧血追蹤中、牙齦偶爾紅腫、只吃溫熱泥狀罐")
            set_active_now = st.checkbox("新增後立即設為 LINE 預設對象", value=True)
            submitted_add = st.form_submit_button("💾 建立毛孩檔案", use_container_width=True)

            if submitted_add:
                if not new_name.strip():
                    st.error("請輸入毛孩姓名！")
                else:
                    # 自動繼承既有已綁定的 owner_line_id，避免新增貓咪後主人被誤判為保母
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

# 轉為 DataFrame 並安全處理時間與 NaN
logs_df = pd.DataFrame(logs_raw)
if not logs_df.empty:
    logs_df["timestamp"] = pd.to_datetime(logs_df["timestamp"], utc=True, errors="coerce").dt.tz_convert("Asia/Taipei")
    for col in ("food_g", "water_ml", "weight_kg"):
        logs_df[col] = pd.to_numeric(logs_df[col], errors="coerce")

# 展開血檢含 extra_metrics（貧血 HCT/HGB、發炎 WBC/fSAA、血鉀 K+、肝指數 ALT）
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

# === 頁面頂部摘要與安全護欄 ===
st.title(f"🐾 {selected_cat['name']}｜跨系統照護儀表板")
meta_line = (
    f"**年齡**：{selected_cat.get('age_years', '?')} 歲 ｜ "
    f"**分級**：{selected_cat.get('ckd_stage', 'CKD')} ｜ "
    f"**基準體重**：{selected_cat.get('baseline_weight_kg', '-')} kg ｜ "
    f"**每日目標**：食量 {selected_cat.get('target_food_g', '-')}g / 飲水 {selected_cat.get('target_water_ml', '-')}ml"
)
st.markdown(meta_line)
if selected_cat.get("notes"):
    st.info(f"📝 **共病／照護備註**：{selected_cat['notes']}")

if guardrail["is_red_flag"]:
    st.error(guardrail["mandatory_warning"])
else:
    st.success("✅ 目前確定性安全護欄狀態正常（未觸發體重驟降或連續拒食紅旗）")

# ==============================================================================
# 視角 1：飼主端（完整趨勢、共病血檢視覺化、網頁快速紀錄）
# ==============================================================================
if view_role == role_options[0]:
    # 頂部 KPI 卡片（完整處理 NaN）
    valid_weights = logs_df["weight_kg"].dropna() if not logs_df.empty else pd.Series(dtype=float)
    valid_foods = logs_df["food_g"].dropna().head(7) if not logs_df.empty else pd.Series(dtype=float)
    valid_waters = logs_df["water_ml"].dropna().head(7) if not logs_df.empty else pd.Series(dtype=float)

    latest_w = valid_weights.iloc[0] if not valid_weights.empty else None
    base_w = selected_cat.get("baseline_weight_kg")
    w_delta = f"{(latest_w - base_w) / base_w * 100:+.1f}% vs 基準" if (latest_w is not None and base_w) else None

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("⚖️ 最新體重", f"{latest_w:.2f} kg" if latest_w is not None else "尚無紀錄", w_delta)
    c2.metric("🥣 近 7 筆平均食量", f"{valid_foods.mean():.0f} g" if not valid_foods.empty else "尚無紀錄")
    c3.metric("💧 近 7 筆平均飲水", f"{valid_waters.mean():.0f} ml" if not valid_waters.empty else "尚無紀錄")
    c4.metric("📋 累積照護紀錄", f"{len(logs_raw)} 次")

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
                if base_w:
                    fig_w.add_hline(y=base_w, line_dash="dot", annotation_text=f"基準 {base_w}kg")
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

    # 跨系統全套血檢與共病指標（腎臟＋貧血＋發炎＋血鉀）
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

    # 最近照護明細（含牙齦／體態影像觀察筆記）
    st.subheader("🗂️ 最近照護紀錄明細（含牙齦與體態觀察）")
    if not logs_df.empty:
        disp = logs_df[["timestamp", "recorder_name", "recorder_role", "food_g", "water_ml", "weight_kg", "mood_note"]].copy()
        disp["timestamp"] = disp["timestamp"].dt.strftime("%Y-%m-%d %H:%M")
        disp.columns = ["時間", "紀錄者", "角色", "食量(g)", "飲水(ml)", "體重(kg)", "備註與影像觀察"]
        st.dataframe(disp.head(20), use_container_width=True, hide_index=True)

# ==============================================================================
# 視角 2：合作醫院端（30 秒一頁式 SOAP ＋ 嚴格過濾飼主私人情緒）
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
# 視角 3：代顧保母端（低壓力 SOP ＋ 異常通報說明）
# ==============================================================================
else:
    st.subheader("🤝 代顧保母端：低壓力照護 SOP 與交接")
    st.info("💡 使用提醒：請直接用您的 LINE 傳送飲食回報、牙齦或體態照片給官方帳號。正常吃喝會靜默建檔，若偵測到異常系統將自動推播通知主人。")

    if st.button("📋 生成／重新整理最新代顧 SOP 清單", type="primary"):
        with st.spinner("正在依據最新毛孩檔案生成低壓力代顧清單..."):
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