# 基地周遭素模 — PMTiles 建物框 + 高度擠出成白模

給一個中心經緯度、一個範圍（500 或 300 公尺），後台自動去抓 NLSC 建物資料，
把方框內的建物框依高度擠出成乾淨矩形的 LOD1 白模，輸出 OBJ / DXF / GeoJSON，
進 SketchUp 當基地周遭環境示意用。基地內留空，等設計定案後再放。

不用 QGIS、不用付費申請、不用 Google 3D 網格。

## 來源與授權（先看這段）

- 資料集：Hugging Face `yhzkiki/taiwan-nlsc-buildings`
  https://huggingface.co/datasets/yhzkiki/taiwan-nlsc-buildings
- 內容：2026 年 10 月由公開 NLSC I3S 服務收成，全臺 22 縣市約 706 萬棟，
  PMTiles v3、圖層 `building`、zoom 14、欄位 `h`（離地高度，公尺）、
  `q`（高度品質：reported 為官方 BUILD_H）、`fl`、`id`（BUILD_ID）。
  臺北檔 `nlsc-taipei-114.pmtiles` 為臺北市都發局 114 年版 LoD1。
- 出處：內政部國土測繪中心三維建物模型；各縣市都發局 LoD1。
- **授權提醒：manifest 寫 Government Open Data License TW 1.0，但同時寫
  「授權是否明確涵蓋 I3S 服務，尚待與 NLSC 確認」；資料集頁面寫
  「非商業使用並保留出處」。所以產出的檔案只能非商業使用、保留出處；
  正式對外交付前，請另查 NLSC／都發局的授權說明，不要直接當成已確認授權的交付物。**

## 產出什麼

| 檔案 | 說明 |
| --- | --- |
| `<name>.obj` | 主檔，單一白色材質，建議先用這個進 SketchUp |
| `<name>.mtl` | 單一材質 `white_massing`，請和 OBJ 放同一資料夾 |
| `<name>.dxf` | 備用，3DFACE，圖層 `surroundings`（白）／`site_area_check`（紅） |
| `footprints-<size>m.geojson` | 建物框（WGS84），含 `id`、`h`、`q`、`group`、`area_m2` |
| `README-<size>m.md` | 該次產出的來源、統計、注意事項 |
| `stats.json` | 數量與高度統計（給程式 / CI 驗證用） |

座標一律本地公尺：原點 = 中心點，X = E − 中心 E、Y = N − 中心 N、Z 從 0 起，
單位公尺，不要再用 TWD97 大座標。

## 本地用法

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows：.venv\Scripts\activate
pip install -r requirements.txt

# 大龍段二小段 154-1，500 公尺見方
python surroundings.py --lat 25.075203 --lon 121.516761 --size 500 --out out

# 300 公尺見方
python surroundings.py --lat 25.075203 --lon 121.516761 --size 300 --out out-300

# 離線：事先下載好的 PMTiles 檔
python surroundings.py --lat 25.075203 --lon 121.516761 --size 500 \
    --out out --pmtiles-file /path/to/nlsc-taipei-114.pmtiles
```

第一次執行會自動從 Hugging Face 下載對應縣市的 PMTiles（臺北約 13 MB，
高雄約 24 MB），下載後對 manifest 的 SHA256，不符就報錯停止；已下載過且
SHA 相符就跳過下載，檔放在 `./data/`。不要把 `*.pmtiles` 推進 repo。

## GitHub Actions 用法

不用架伺服器，不用在本機裝 Python。

1. 把這個 repo 推上 GitHub（私有 repo 也可以）。
2. 到 repo 頁面 **Actions → build-surroundings → Run workflow**。
3. 輸入 `lat`、`lon`、`size`（300 或 500），按 **Run workflow**。
4. 等它跑完（約 1–2 分鐘），到該次執行頁面下方 **Artifacts**
   下載 `surroundings-<size>m`，解開就是 OBJ、DXF、GeoJSON、README、stats.json。
5. Artifact 會保留 90 天，過期要重跑。

## Streamlit 用法（網頁版）

```bash
pip install -r requirements.txt
streamlit run app.py
```

開瀏覽器到 `http://localhost:8501`，輸入經緯度、選範圍，按
「產生周遭素模」，跑完可以直接下載 zip（OBJ、MTL、DXF、GeoJSON、README）。
也可以部署到 Streamlit Community Cloud 或 Hugging Face Spaces，
分享連結給同事用，不用每個人裝 Python。

## `site_area_check` 是什麼，一定要手動確認

程式會把質心距中心 < 80 公尺的建物另外分一組 `site_area_check`
（OBJ 的 `g site_area_check`、DXF 的紅色圖層）。

- **這不是基地的地籍界線。** 沒有精確地籍框可以自動挖空，80 公尺只是
  方便檢查的代理範圍，裡面大多數是周遭鄰房。
- **不要整組刪掉**，否則會留一個直徑約 160 公尺的大洞。
- 正確做法：在 SketchUp 裡先隱藏 `surroundings`，只看 `site_area_check`，
  一棟一棟對照地籍／現況，只刪真正落在基地宗地內的建物，其餘移回周遭；
  刪完後基地留空。

## 限制

- Z 是離地高度（`h`），地面統一為 0，沒有地形起伏；不要拿本檔做
  坡度、淹水或絕對高程判斷。
- 框是 LOD1 屋頂輪廓，不是精確建築外牆；屋頂形式、陽台、鐵皮等細節沒有。
- 缺一棟不代表那裡是空地，不要把本檔當完整性證明。
- 邊緣棟會被裁切成半棟，示意時不要把邊緣半棟當完整建物。
- 臺中東／西兩個 PMTiles 檔範圍重疊，程式會取 bounds 中心最近者；
  若在交界處有疑慮，用 `--county 臺中市` 並自行比對，或直接指定
  `--pmtiles-file`。
- 匯入 Blender 時方向會躺平：那是 Blender 匯入預設把 Y 當上，
  本檔是 Z 朝上，匯入時把 Up 軸改成 Z，或在 SketchUp 匯入後再轉即可。

## 檔案結構

```text
surroundings.py                  # 唯一主程式：抽取 + 擠出 + 輸出
manifest.json                    # 縣市、檔名、bounds、SHA256（2026-10-27）
requirements.txt                 # Python 3.12，版本已寫死
app.py                           # Streamlit 網頁版
.github/workflows/build-surroundings.yml
```

## 測試（已通過，2026-12-07）

大龍段二小段 154-1，25.075203, 121.516761，500 公尺：

- 1,097 棟、1,099 個盒子（id `83974` 為 MultiPolygon，分成 2 個盒子，
  另有 1 棟新增的邊緣棟也是 MultiPolygon）
- 高度 2.36–53.90 公尺、中位數 12.95 公尺（以棟計；以盒子計 12.96），
  全部 `q=reported`；`site_area_check` 161 個盒子，與舊版相同
- 頂面總面積 88,311.9 平方公尺；OBJ 22,472 個頂點、40,844 個三角面，
  無 NaN、面索引最大值 = 頂點數；DXF 回讀 40,844 個 3DFACE，
  圖層 `surroundings` 34,136 個、`site_area_check` 6,708 個，單位公尺
- 與 2026-12-07 舊程式（extract.py + build.py）產出的成品對照：
  舊版 1,096 棟、1,097 個盒子、面積 88,177.6 平方公尺。
  差異只有邊界定義：舊版用經緯度方框裁切（度數換算，約 1 公尺較窄），
  新版改在 TWD97 公尺空間裁切（方框以 TWD97 為準，中心 ± size/2），
  淨差 1 棟（新增 `81687`、`83008`，減少 `82757`，全是邊緣碎片），
  其餘統計（高度範圍、中位數、site_area_check、q）皆一致。
  新版 OBJ 的 X 範圍剛好是 -250.0 至 +250.0（舊版 -250.5 至 +250.8，
  是經緯度框超出 TWD97 框的痕跡），已修正。
- 300 公尺 smoke test：482 棟、484 個盒子，`site_area_check` 仍為 161，
  高度 2.36–53.90 公尺。
- Streamlit AppTest：載入無例外，按「產生周遭素模」約 19 秒完成，
  成功訊息與 6 個輸出檔皆正確；CLI 下載路徑（Hugging Face 下載 +
  SHA256 驗證）與快取跳過路徑皆已實測通過。
