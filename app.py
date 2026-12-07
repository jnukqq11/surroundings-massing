"""基地周遭素模 — Streamlit 網頁版（最簡版）.

輸入經緯度、範圍，按按鈕就呼叫 surroundings.py 產生白模，
跑完提供 zip 下載。PMTiles 會快取在 ./data/，第一次按縣市下載。
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
OUT_ROOT = ROOT / "out-streamlit"


st.set_page_config(page_title="基地周遭素模", layout="centered")
st.title("基地周遭素模")
st.caption("輸入中心經緯度、範圍，產生 NLSC 建物白模 OBJ / DXF（LOD1，素模、無貼圖）")
st.warning("授權提醒：只能非商業使用、保留出處；正式對外交付前請另查 "
           "NLSC／都發局授權。`site_area_check` 不是地籍界線，進 SketchUp "
           "後要一棟一棟對照地籍，只刪真正落在基地內的建物，不要整組刪。")

lat = st.number_input("中心緯度 lat", value=25.075203, format="%.6f")
lon = st.number_input("中心經度 lon", value=121.516761, format="%.6f")
size = st.selectbox("範圍（公尺見方）", [500, 300], index=0)
name = st.text_input("輸出檔名主體（可留空）", value="")

if st.button("產生周遭素模"):
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        st.error("經緯度超出範圍，請檢查。")
        st.stop()
    out_dir = OUT_ROOT / f"surroundings-{size}m"
    cmd = [sys.executable, str(ROOT / "surroundings.py"),
           "--lat", str(lat), "--lon", str(lon), "--size", str(size),
           "--out", str(out_dir), "--pmtiles-dir", str(DATA_DIR)]
    if name.strip():
        cmd += ["--name", name.strip()]
    with st.spinner("產生中…第一次會下載該縣市的 PMTiles（約 13–25 MB），請稍等。"):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    st.code(proc.stdout[-4000:] or "(無輸出)")
    if proc.returncode != 0:
        st.error("產生失敗，請看上方輸出。")
        st.code(proc.stderr[-4000:] or "(無錯誤輸出)")
        st.stop()
    stats = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
    st.success(f"完成：{stats['features']:,} 棟、{stats['boxes']:,} 個盒子，"
               f"高度 {stats['h_min']:.2f}–{stats['h_max']:.2f} m、"
               f"中位數 {stats['h_median']:.2f} m，"
               f"縣市 {stats['county']}，`site_area_check` {stats['site_area_check']:,} 個盒子。")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(out_dir.iterdir()):
            if p.is_file():
                zf.write(p, arcname=p.name)
    st.download_button("下載 zip（OBJ / MTL / DXF / GeoJSON / README / stats.json）",
                       data=buf.getvalue(),
                       file_name=f"surroundings-{size}m.zip",
                       mime="application/zip")
