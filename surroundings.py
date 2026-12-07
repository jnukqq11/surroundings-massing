#!/usr/bin/env python3
"""基地周遭素模：NLSC 建物 PMTiles -> 乾淨矩形 LOD1 白模 (OBJ/DXF/GeoJSON).

來源：Hugging Face yhzkiki/taiwan-nlsc-buildings，2026-10 由公開 NLSC I3S
服務收成，PMTiles v3、圖層 building、zoom 14、欄位 h (離地高度, m)、
q (高度品質)、fl、id (BUILD_ID)。
出處：內政部國土測繪中心三維建物模型；各縣市都發局 LoD1。
授權：manifest 寫 Government Open Data License TW 1.0，但同時註明
「授權是否明確涵蓋 I3S 服務，尚待與 NLSC 確認」；資料集頁面寫
「非商業使用並保留出處」。本程式產出的檔案只能非商業使用、保留
出處；正式對外交付前，請另查 NLSC / 都發局的授權說明。

流程（保留原本 extract.py + build.py 的邏輯，只把寫死的
大龍段 154-1、臺北、500 m 改成參數）：
  1. 依經緯度查 manifest.json 的 archives bounds，決定縣市與 PMTiles 檔名
  2. 從 Hugging Face 下載該檔（已存在且 SHA256 相符就跳過下載），對 SHA256
  3. 算出中心 TWD97 (EPSG:3826) +- size/2 的方框，換算回經緯度方框當預篩
  4. 讀 PMTiles 圖磚 (zoom 14, 向外擴 1 格)，解 MVT、轉經緯度、
     依 BUILD_ID 合併跨圖磚的同一棟；在 TWD97 公尺空間裁切到方框內
     （方框以 TWD97 為準；2026-12-07 舊程式用經緯度方框裁切，約 1 公尺
     較窄，大龍段會差 1 棟邊緣碎片，見 README「測試」一節）
  5. 每棟依 h 擠出成盒子，轉成本地公尺座標 (原點=中心, Z 從 0 起)，
     寫 OBJ (單一白色材質)、DXF (3DFACE)、GeoJSON、README、stats.json

用法：
  python surroundings.py --lat 25.075203 --lon 121.516761 --size 500 --out out
  python surroundings.py --lat 25.075203 --lon 121.516761 --size 300 \\
      --out out-300 --name Dalong-154-1-surroundings-300m
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import statistics
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

import mapbox_earcut
import mapbox_vector_tile
import numpy as np
from pmtiles.reader import MmapSource, Reader
from pyproj import Transformer
from shapely.geometry import box as shapely_box
from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import transform as shp_transform
from shapely.ops import unary_union

HF_BASE = "https://huggingface.co/datasets/yhzkiki/taiwan-nlsc-buildings/resolve/main"
Z = 14
EXTENT = 16384
SITE_CHECK_RADIUS_M = 80.0  # 質心距中心 < 80 m 者分到 site_area_check，見 README
TRANS_LL_TO_3826 = Transformer.from_crs("EPSG:4326", "EPSG:3826", always_xy=True)
TRANS_3826_TO_LL = Transformer.from_crs("EPSG:3826", "EPSG:4326", always_xy=True)


def fail(msg: str) -> "SystemExit":
    print(f"錯誤：{msg}", file=sys.stderr)
    raise SystemExit(1)


# ---------------------------------------------------------------- manifest / 下載
def load_manifest(manifest_path: Path) -> dict:
    if not manifest_path.is_file():
        fail(f"找不到 manifest.json：{manifest_path}（請確認它與 surroundings.py 在同一層）")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def find_archive(lat: float, lon: float, manifest: dict, county: str | None = None) -> dict:
    """依經緯度查 archives bounds；臺中東/西兩檔範圍重疊時取 bounds 中心最近者。"""
    archives = manifest.get("archives", [])
    if county:
        hits = [a for a in archives if a.get("county") == county or a.get("part") == county]
        if not hits:
            fail(f"manifest 沒有這個縣市：{county}")
        return hits[0]
    hits = []
    for a in archives:
        w, s, e, n = a["bounds"]  # [lon_min, lat_min, lon_max, lat_max]
        if w <= lon <= e and s <= lat <= n:
            cx, cy = (w + e) / 2, (s + n) / 2
            hits.append((math.hypot(lon - cx, lat - cy), a))
    if not hits:
        fail(f"經緯度 {lat}, {lon} 不在 manifest 任何縣市的 bounds 內，請檢查座標")
    hits.sort(key=lambda t: t[0])
    if len(hits) > 1:
        # bounds 是外接矩形，相鄰縣市會重疊（例如臺北/新北），取中心最近者
        names = "、".join(h[1]["county"] for h in hits)
        print(f"注意：該點落在 {len(hits)} 個檔案範圍內（{names}，bounds 為外接矩形"
              f"所以會重疊），取 bounds 中心最近者：{hits[0][1]['county']} / {hits[0][1]['file']}")
    return hits[0][1]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_pmtiles(archive: dict, pmtiles_dir: Path, pmtiles_file: Path | None = None) -> Path:
    """取得 PMTiles 檔：--pmtiles-file 優先；否則看 pmtiles-dir/<檔名>，
    已存在且 SHA256 相符就跳過下載，否則從 Hugging Face 下載並對 SHA256。"""
    if pmtiles_file is not None:
        if not pmtiles_file.is_file():
            fail(f"--pmtiles-file 指定的檔案不存在：{pmtiles_file}")
        print(f"使用指定的 PMTiles：{pmtiles_file}（不驗 SHA，請自行確認）")
        return pmtiles_file
    pmtiles_dir.mkdir(parents=True, exist_ok=True)
    path = pmtiles_dir / archive["file"]
    expected = archive["sha256"]
    if path.is_file():
        got = sha256_file(path)
        if got == expected:
            print(f"PMTiles 已存在且 SHA256 相符，跳過下載：{path}")
            return path
        print(f"警告：{path} 已存在但 SHA256 不符（{got} != {expected}），重新下載")
    url = f"{HF_BASE}/{archive['file']}"
    print(f"下載 PMTiles：{url}（{archive['bytes'] / 1e6:.1f} MB）")
    tmp = path.with_suffix(".tmp")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "surroundings-massing/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
    except urllib.error.URLError as e:
        if tmp.exists():
            tmp.unlink()
        fail(f"下載 PMTiles 失敗：{e}（網址 {url}）")
    got = sha256_file(tmp)
    if got != expected:
        tmp.unlink()
        fail(f"PMTiles SHA256 不符：下載得到 {got}，manifest 記載 {expected}，已刪除暫存檔")
    tmp.replace(path)
    print(f"下載完成且 SHA256 相符：{path}")
    return path


# ---------------------------------------------------------------- 抽取 (原 extract.py)
def lonlat_to_tile(lon: float, lat: float, z: int = Z) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    latr = math.radians(lat)
    y = int((1 - math.log(math.tan(latr) + 1 / math.cos(latr)) / math.pi) / 2 * n)
    return x, y


def tile_coord_to_lonlat(tx: int, ty: int, px: float, py: float,
                         extent: int = EXTENT, z: int = Z) -> tuple[float, float]:
    # px 向東；decoder 的 py 翻轉過，py=extent 是北邊
    n = 2 ** z
    lon = (tx + px / extent) / n * 360 - 180
    y_frac = ty + (1 - py / extent)  # 從北起算的分數 y
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y_frac / n))))
    return lon, lat


def convert_geom(geom: dict, tx: int, ty: int) -> dict | None:
    def conv_ring(ring):
        return [tile_coord_to_lonlat(tx, ty, x, y) for x, y in ring]

    def conv_poly(poly):
        return [conv_ring(r) for r in poly]

    t = geom["type"]
    if t == "Polygon":
        return {"type": "Polygon", "coordinates": conv_poly(geom["coordinates"])}
    if t == "MultiPolygon":
        return {"type": "MultiPolygon",
                "coordinates": [conv_poly(p) for p in geom["coordinates"]]}
    return None


def extract_selected(pmtiles_path: Path, bbox_ll, cx_e: float, cx_n: float,
                     e_min: float, e_max: float, n_min: float, n_max: float) -> list[dict]:
    lon_min, lat_min, lon_max, lat_max = bbox_ll.bounds
    x0, y0 = lonlat_to_tile(lon_min, lat_max)
    x1, y1 = lonlat_to_tile(lon_max, lat_min)
    print(f"圖磚範圍 x {x0}-{x1} y {y0}-{y1}")
    tiles = [(x, y) for x in range(x0 - 1, x1 + 2) for y in range(y0 - 1, y1 + 2)]
    by_id: defaultdict[str, list] = defaultdict(list)
    props_by_id: dict[str, dict] = {}
    tile_counts: dict = {}
    with open(pmtiles_path, "rb") as f:
        reader = Reader(MmapSource(f))
        for tx, ty in tiles:
            data = reader.get(Z, tx, ty)
            if not data:
                tile_counts[(tx, ty)] = 0
                continue
            dec = mapbox_vector_tile.decode(gzip.decompress(data))
            feats = dec.get("building", {}).get("features", [])
            tile_counts[(tx, ty)] = len(feats)
            for ft in feats:
                p = ft["properties"]
                bid = str(p.get("id"))
                g = convert_geom(ft["geometry"], tx, ty)
                if g is None:
                    continue
                try:
                    geom = shape(g)
                except Exception as e:  # noqa: BLE001 - 來源幾何偶有壞檔，跳過並印出
                    print(f"shape 失敗 {bid}: {e}", file=sys.stderr)
                    continue
                if not geom.is_valid:
                    try:
                        geom = geom.buffer(0)
                    except Exception:  # noqa: BLE001
                        pass
                by_id[bid].append(geom)
                if bid not in props_by_id:
                    props_by_id[bid] = p
    print(f"圖磚內建物數：{tile_counts}；不重複 id：{len(by_id)}")
    merged = {}
    for bid, geoms in by_id.items():
        if len(geoms) == 1:
            merged[bid] = geoms[0]
        else:
            try:
                merged[bid] = unary_union(geoms)
            except Exception:  # noqa: BLE001
                merged[bid] = geoms[0]
    selected = []
    n_no_h = n_bad_h = 0
    bbox_3826 = shapely_box(e_min, n_min, e_max, n_max)
    for bid, geom in merged.items():
        if geom.is_empty or not geom.intersects(bbox_ll):
            continue
        # 在 TWD97 公尺空間裁切（方框以 TWD97 為準）；裁完轉回經緯度供下游使用
        g3826_full = shp_transform(TRANS_LL_TO_3826.transform, geom)
        if not g3826_full.intersects(bbox_3826):
            continue
        clipped3826 = g3826_full.intersection(bbox_3826)
        if clipped3826.is_empty or clipped3826.area <= 0:
            continue
        if clipped3826.geom_type == "GeometryCollection":
            parts = [g for g in clipped3826.geoms
                     if g.geom_type in ("Polygon", "MultiPolygon") and g.area > 0]
            if not parts:
                continue
            clipped3826 = unary_union(parts)
        clipped_ll = shp_transform(TRANS_3826_TO_LL.transform, clipped3826)
        p = props_by_id[bid]
        h = p.get("h")
        if not isinstance(h, (int, float)):
            n_no_h += 1
            continue
        if h <= 0:
            n_bad_h += 1
            continue
        centroid = list(clipped3826.centroid.coords)[0]
        selected.append({"id": bid, "h": h, "q": p.get("q"), "fl": p.get("fl"),
                         "ge": p.get("ge"), "geom_ll": mapping(clipped_ll),
                         "geom_3826_bounds": list(clipped3826.bounds),
                         "centroid_3826": centroid})
    hs = [s["h"] for s in selected]
    print(f"選取與方框相交：{len(selected)} 棟；h 缺失排除 {n_no_h} 棟、h<=0 排除 {n_bad_h} 棟")
    print(f"h 品質：{Counter(s['q'] for s in selected)}")
    if hs:
        print(f"h 最小 {min(hs):.2f} 中位數 {statistics.median(hs):.2f} "
              f"平均 {statistics.mean(hs):.2f} 最大 {max(hs):.2f}")
    inside = sum(1 for o in selected
                 if e_min <= o["geom_3826_bounds"][0] and o["geom_3826_bounds"][2] <= e_max
                 and n_min <= o["geom_3826_bounds"][1] and o["geom_3826_bounds"][3] <= n_max)
    print(f"完全在 TWD97 方框內（裁切後應全數）：{inside}")
    n_check = sum(1 for o in selected
                  if o["centroid_3826"]
                  and math.hypot(o["centroid_3826"][0] - cx_e, o["centroid_3826"][1] - cx_n) < SITE_CHECK_RADIUS_M)
    print(f"質心距中心 < {SITE_CHECK_RADIUS_M:.0f} m（site_area_check）：{n_check} 棟")
    return selected


# ---------------------------------------------------------------- 擠出與輸出 (原 build.py)
def to_local(geom_ll, cx_e: float, cx_n: float):
    g = shp_transform(TRANS_LL_TO_3826.transform, geom_ll)
    return shp_transform(lambda x, y: (x - cx_e, y - cx_n), g)


def triangulate_poly(poly):
    """頂面三角化（含內洞，用 earcut）；回傳 3 個本地 (x, y) 點的三角形清單。"""
    poly = orient(poly, sign=1.0)
    coords: list = list(poly.exterior.coords)[:-1]
    ring_ends = [len(coords)]
    for interior in poly.interiors:
        coords.extend(list(interior.coords)[:-1])
        ring_ends.append(len(coords))
    if len(coords) < 3:
        return []
    try:
        tris = mapbox_earcut.triangulate_float64(
            np.array(coords, dtype="float64"), np.array(ring_ends, dtype="uint32"))
    except Exception as e:  # noqa: BLE001
        print(f"earcut 失敗：{e}")
        return []
    return [(coords[tris[i]], coords[tris[i + 1]], coords[tris[i + 2]])
            for i in range(0, len(tris), 3)]


def build_outputs(selected: list[dict], out: Path, stem: str, lat: float, lon: float,
                  cx_e: float, cx_n: float, size: int, archive: dict,
                  e_min: float, e_max: float, n_min: float, n_max: float) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    boxes: list[dict] = []
    geojson_features: list[dict] = []
    for o in selected:
        g_ll = shape(o["geom_ll"])
        g_local = to_local(g_ll, cx_e, cx_n)
        parts = list(g_local.geoms) if g_local.geom_type == "MultiPolygon" else [g_local]
        cx, cy = o["centroid_3826"]
        dist = math.hypot(cx - cx_e, cy - cx_n)
        group = "site_area_check" if dist < SITE_CHECK_RADIUS_M else "surroundings"
        for pi, part in enumerate(parts):
            if part.is_empty or part.area <= 0:
                continue
            part = orient(part, sign=1.0)
            boxes.append({"id": o["id"], "part": pi, "group": group, "h": float(o["h"]),
                          "q": o.get("q"), "poly": part, "area_m2": float(part.area),
                          "dist_m": float(dist)})
        geojson_features.append({
            "type": "Feature", "geometry": o["geom_ll"],
            "properties": {"id": o["id"], "h": o["h"], "q": o.get("q"), "fl": o.get("fl"),
                           "ge": o.get("ge"), "group": group,
                           "area_m2": round(float(g_local.area), 2),
                           "centroid_lon": round(float(g_ll.centroid.x), 6),
                           "centroid_lat": round(float(g_ll.centroid.y), 6),
                           "centroid_E": round(float(cx), 2), "centroid_N": round(float(cy), 2),
                           "dist_to_centre_m": round(float(dist), 1)}})
    hs = [b["h"] for b in boxes]
    top_area = sum(b["area_m2"] for b in boxes)
    print(f"盒子：{len(boxes)} 個；surroundings="
          f"{sum(1 for b in boxes if b['group'] == 'surroundings')}、"
          f"site_area_check={sum(1 for b in boxes if b['group'] == 'site_area_check')}")
    print(f"h 最小 {min(hs):.2f} 中位數 {statistics.median(hs):.2f} "
          f"平均 {statistics.mean(hs):.2f} 最大 {max(hs):.2f}；頂面總面積 {top_area:.1f} m²")

    # --- OBJ ---
    obj_path = out / f"{stem}.obj"
    mtl_path = out / f"{stem}.mtl"
    mtl_path.write_text("newmtl white_massing\nKd 0.95 0.95 0.95\n"
                        "Ka 0.95 0.95 0.95\nKs 0.0 0.0 0.0\nillum 1\n", encoding="utf-8")
    v_offset = 1
    total_tris = 0
    with open(obj_path, "w", encoding="utf-8") as f:
        f.write(f"# surroundings massing, {size}m box, local metres, "
                f"origin = site centre {lat}, {lon}\n")
        f.write(f"mtllib {mtl_path.name}\n")
        for b in boxes:
            poly, h = b["poly"], b["h"]
            rings = [list(poly.exterior.coords)[:-1]]
            rings += [list(r.coords)[:-1] for r in poly.interiors]
            verts: list = []
            ring_offsets: list = []
            for ring in rings:
                start = len(verts)
                verts += [(x, y, 0.0) for (x, y) in ring]
                verts += [(x, y, h) for (x, y) in ring]
                ring_offsets.append((start, len(ring)))
            base = v_offset
            f.write(f"\ng {b['group']}\n")
            f.write(f"o building_{b['id']}_{b['part']}\n")
            f.write("usemtl white_massing\n")
            for (x, y, z) in verts:
                assert math.isfinite(x) and math.isfinite(y) and math.isfinite(z)
                f.write(f"v {x:.3f} {y:.3f} {z:.3f}\n")
            v_offset += len(verts)

            def vi(ring_idx, pos, top):
                start, n = ring_offsets[ring_idx]
                return base + start + (n if top else 0) + (pos % n)

            coords_flat: list = []
            for ring in rings:
                coords_flat.extend(ring)
            ring_ends: list = []
            idx = 0
            for ring in rings:
                idx += len(ring)
                ring_ends.append(idx)
            tris_idx = mapbox_earcut.triangulate_float64(
                np.array(coords_flat, dtype="float64"), np.array(ring_ends, dtype="uint32"))

            def top_idx(k):
                s = 0
                for ri, ring in enumerate(rings):
                    n = len(ring)
                    if s <= k < s + n:
                        start, _ = ring_offsets[ri]
                        return base + start + n + (k - s)
                    s += n
                raise ValueError(k)

            def bot_idx(k):
                s = 0
                for ri, ring in enumerate(rings):
                    n = len(ring)
                    if s <= k < s + n:
                        start, _ = ring_offsets[ri]
                        return base + start + (k - s)
                    s += n
                raise ValueError(k)

            faces: list = []
            for i in range(0, len(tris_idx), 3):
                ia, ib, ic = tris_idx[i], tris_idx[i + 1], tris_idx[i + 2]
                faces.append((top_idx(ia), top_idx(ib), top_idx(ic)))
                faces.append((bot_idx(ic), bot_idx(ib), bot_idx(ia)))
                total_tris += 2
            for ri, ring in enumerate(rings):
                n = len(ring)
                for j in range(n):
                    j2 = (j + 1) % n
                    b0, b1 = vi(ri, j, False), vi(ri, j2, False)
                    t0, t1 = vi(ri, j, True), vi(ri, j2, True)
                    faces.append((b0, b1, t1))
                    faces.append((b0, t1, t0))
                    total_tris += 2
            for (a, b_, c) in faces:
                f.write(f"f {a} {b_} {c}\n")
    n_vertices = v_offset - 1
    print(f"OBJ：{obj_path} 頂點 {n_vertices}、三角面 {total_tris}")

    # --- DXF (ezdxf, 每個三角形一個 3DFACE) ---
    import ezdxf
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.M
    doc.layers.add("surroundings", color=7)
    doc.layers.add("site_area_check", color=1)
    msp = doc.modelspace()
    dxf_tris = 0
    for b in boxes:
        poly, h, layer = b["poly"], b["h"], b["group"]
        for (a, bb, c) in triangulate_poly(poly):
            msp.add_3dface([(a[0], a[1], h), (bb[0], bb[1], h), (c[0], c[1], h)],
                           dxfattribs={"layer": layer})
            msp.add_3dface([(c[0], c[1], 0), (bb[0], bb[1], 0), (a[0], a[1], 0)],
                           dxfattribs={"layer": layer})
            dxf_tris += 2
        rings = [list(poly.exterior.coords)[:-1]] + [list(r.coords)[:-1] for r in poly.interiors]
        for ring in rings:
            n = len(ring)
            for j in range(n):
                x0, y0 = ring[j]
                x1, y1 = ring[(j + 1) % n]
                msp.add_3dface([(x0, y0, 0), (x1, y1, 0), (x1, y1, h)],
                               dxfattribs={"layer": layer})
                msp.add_3dface([(x0, y0, 0), (x1, y1, h), (x0, y0, h)],
                               dxfattribs={"layer": layer})
                dxf_tris += 2
    dxf_path = out / f"{stem}.dxf"
    doc.saveas(str(dxf_path))
    print(f"DXF：{dxf_path} 3DFACE {dxf_tris}")

    # --- GeoJSON ---
    gj_path = out / f"footprints-{size}m.geojson"
    gj = {"type": "FeatureCollection", "features": geojson_features,
          "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}}}
    gj_path.write_text(json.dumps(gj, ensure_ascii=False), encoding="utf-8")
    print(f"GeoJSON：{gj_path} {len(geojson_features)} 個 Feature")

    stats = {
        "lat": lat, "lon": lon, "size_m": size, "county": archive["county"],
        "pmtiles_file": archive["file"], "pmtiles_sha256": archive["sha256"],
        "centre_E": round(cx_e, 3), "centre_N": round(cx_n, 3),
        "bbox_E": [e_min, e_max], "bbox_N": [n_min, n_max],
        "features": len(geojson_features), "boxes": len(boxes),
        "surroundings": sum(1 for b in boxes if b["group"] == "surroundings"),
        "site_area_check": sum(1 for b in boxes if b["group"] == "site_area_check"),
        "h_min": min(hs), "h_median": statistics.median(hs),
        "h_mean": statistics.mean(hs), "h_max": max(hs),
        "q_counts": dict(Counter(b["q"] for b in boxes)),
        "top_area_m2": round(top_area, 1),
        "obj_vertices": n_vertices, "obj_tris": total_tris, "dxf_tris": dxf_tris,
    }
    (out / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2),
                                     encoding="utf-8")

    readme_path = out / f"README-{size}m.md"
    readme_path.write_text(readme_text(lat, lon, cx_e, cx_n, size, archive, stats,
                                       e_min, e_max, n_min, n_max), encoding="utf-8")
    print(f"README：{readme_path}")
    return stats


def readme_text(lat, lon, cx_e, cx_n, size, archive, stats,
                e_min, e_max, n_min, n_max) -> str:
    return f"""# 基地周遭素模 — {size} 公尺見方

中心：{lat}, {lon}；TWD97(121) E {cx_e:.3f}、N {cx_n:.3f}
範圍：{size} 公尺見方，TWD97 E {e_min:.1f}–{e_max:.1f}、N {n_min:.1f}–{n_max:.1f}
用途：只做基地周遭環境示意用的簡易素模，乾淨矩形 LOD1 盒子，無貼圖、白模。

## 檔案

- `{Path(stats['pmtiles_file']).stem}.obj`（主檔，見下方檔名）— 建議先用 OBJ 進 SketchUp
- 同名 `.mtl` — 單一白色材質 `white_massing`，請和 OBJ 放同一資料夾
- 同名 `.dxf` — 備用，3DFACE，圖層 `surroundings`（白）／`site_area_check`（紅）
- `footprints-{size}m.geojson` — 建物框（WGS84），含 `id`、`h`、`q`、`group`、`area_m2`
- `stats.json` — 數量與高度統計
- 本檔

## 來源與授權（重要，先看）

- 資料集：Hugging Face `yhzkiki/taiwan-nlsc-buildings`
  https://huggingface.co/datasets/yhzkiki/taiwan-nlsc-buildings
- 檔案：`{archive['file']}`，SHA256 `{archive['sha256']}`（已對過）
- 縣市：{archive['county']}，共 {archive['features']:,} 棟；PMTiles v3、圖層 `building`、zoom 14
- 出處：內政部國土測繪中心三維建物模型；各縣市都發局 LoD1
- 授權提醒：manifest 寫 Government Open Data License TW 1.0，但同時寫
  「授權是否明確涵蓋 I3S 服務，尚待與 NLSC 確認」；資料集頁面寫
  「非商業使用並保留出處」。**本批檔案只能非商業使用、保留出處；
  正式對外交付前，請另查 NLSC／都發局的授權說明。**

## 數量與高度統計

- 建物框：{stats['features']:,} 棟；擠出盒子：{stats['boxes']:,} 個
- 分組：`surroundings` {stats['surroundings']:,} 個盒子；
  `site_area_check` {stats['site_area_check']:,} 個盒子
- 高度 `h`（公尺）：最小 {stats['h_min']:.2f}、中位數 {stats['h_median']:.2f}、
  平均 {stats['h_mean']:.2f}、最大 {stats['h_max']:.2f}
- 高度品質 `q`：{stats['q_counts']}
- 頂面總面積（裁切後）：{stats['top_area_m2']:,.1f} 平方公尺
- OBJ：{stats['obj_vertices']:,} 個頂點、{stats['obj_tris']:,} 個三角面

## 座標（已轉本地，不要再用大座標）

- 本地原點 = 基地中心：X = E − {cx_e:.3f}，Y = N − {cx_n:.3f}，Z 從 0 起，單位公尺
- 邊緣棟會被裁切成半棟，示意時不要把邊緣半棟當完整建物

## `site_area_check` 是什麼，一定要手動確認

- 定義：質心距基地中心 < 80 公尺的建物，共 {stats['site_area_check']:,} 個盒子，另放一組
- **這不是基地的地籍界線。** 沒有精確地籍框可以自動挖空，80 公尺只是
  方便檢查的代理範圍，裡面大多數是周遭鄰房，不是基地內的建物
- **不要整組刪掉。** 正確做法：在 SketchUp 裡先把 `surroundings` 隱藏，
  只看 `site_area_check`，一棟一棟對照地籍／現況，**只刪真正落在基地
  宗地內的建物**，其餘移回周遭；刪完後基地留空

## 限制

- Z 是離地高度（`h`），地面統一設為 0，沒有地形起伏；不要拿本檔做
  坡度、淹水或絕對高程判斷
- 框是 LOD1 屋頂輪廓，不是精確建築外牆；屋頂形式、陽台、鐵皮等細節沒有
- 缺一棟不代表那裡是空地，不要把本檔當完整性證明
"""


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="基地周遭素模：PMTiles 建物框 + 高度 -> 白模 OBJ/DXF")
    ap.add_argument("--lat", type=float, required=True, help="中心緯度，例如 25.075203")
    ap.add_argument("--lon", type=float, required=True, help="中心經度，例如 121.516761")
    ap.add_argument("--size", type=int, default=500, choices=[300, 500],
                    help="方框邊長（公尺），預設 500")
    ap.add_argument("--out", type=Path, required=True, help="輸出資料夾")
    ap.add_argument("--name", type=str, default=None,
                    help="輸出檔名主體，預設 surroundings-<size>m")
    ap.add_argument("--pmtiles-dir", type=Path, default=Path("data"),
                    help="PMTiles 快取資料夾，預設 ./data")
    ap.add_argument("--pmtiles-file", type=Path, default=None,
                    help="直接指定已下載的 PMTiles 檔（離線用，跳過下載與 SHA 驗證）")
    ap.add_argument("--manifest", type=Path, default=None,
                    help="manifest.json 路徑，預設為 surroundings.py 同層的 manifest.json")
    ap.add_argument("--county", type=str, default=None,
                    help="強制指定縣市（例如 臺北市；臺中東/西重疊時可用來指定）")
    args = ap.parse_args(argv)

    if not (-90 <= args.lat <= 90 and -180 <= args.lon <= 180):
        fail(f"經緯度超出範圍：lat={args.lat} lon={args.lon}")
    manifest_path = args.manifest or (Path(__file__).resolve().parent / "manifest.json")
    manifest = load_manifest(manifest_path)
    archive = find_archive(args.lat, args.lon, manifest, args.county)
    print(f"縣市：{archive['county']}；PMTiles：{archive['file']}（{archive['features']:,} 棟）")
    pmtiles_path = ensure_pmtiles(archive, args.pmtiles_dir, args.pmtiles_file)

    cx_e, cx_n = TRANS_LL_TO_3826.transform(args.lon, args.lat)
    half = args.size / 2
    e_min, e_max = cx_e - half, cx_e + half
    n_min, n_max = cx_n - half, cx_n + half
    # 經緯度方框：由 TWD97 方框四角反推（TWD97 方框為準）
    corners_ll = [TRANS_3826_TO_LL.transform(e, n)
                  for e, n in [(e_min, n_min), (e_min, n_max), (e_max, n_min), (e_max, n_max)]]
    lon_min = min(c[0] for c in corners_ll)
    lon_max = max(c[0] for c in corners_ll)
    lat_min = min(c[1] for c in corners_ll)
    lat_max = max(c[1] for c in corners_ll)
    bbox_ll = shapely_box(lon_min, lat_min, lon_max, lat_max)
    print(f"中心 TWD97 E {cx_e:.3f} N {cx_n:.3f}；方框 E {e_min:.1f}–{e_max:.1f} "
          f"N {n_min:.1f}–{n_max:.1f}；經緯度 {lon_min:.6f}–{lon_max:.6f}, {lat_min:.6f}–{lat_max:.6f}")

    selected = extract_selected(pmtiles_path, bbox_ll, cx_e, cx_n, e_min, e_max, n_min, n_max)
    if not selected:
        fail("方框內沒有建物，請檢查經緯度是否正確（或該處本來就沒有建物）")
    stem = args.name or f"surroundings-{args.size}m"
    stats = build_outputs(selected, args.out, stem, args.lat, args.lon,
                          cx_e, cx_n, args.size, archive, e_min, e_max, n_min, n_max)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"完成：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
