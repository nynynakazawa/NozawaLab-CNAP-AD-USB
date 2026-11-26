# 校正ファイルの置き場所

実験計測コンソール（`Analysis/measurement/console/`）は、このフォルダの `*.json` のうち `valid_from` があるものを校正ファイルとして一覧に出す。

作り方は CNAP の README の「補助スクリプト（calibration_helper.py）」と、Obsidian の `RealTime-IBI&BP/CNAP_校正点の測り方_手順書_20261124.md` を参照。`build` の出力先をこのフォルダにする:

```bash
python calibration_helper.py build --session calib_YYYYMMDD --check 5 --out calibrations/calibration_YYYYMMDD.json
```

配線や CNAP の Analog Out 設定を変えたら、古いファイルに `valid_until` を書いて期間を閉じ、新しいファイルを作る。
