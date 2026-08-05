# CNAP AUX リアルタイム取得

このディレクトリでは、通常はこれだけで動きます。

```bash
cd /Users/nakazawa/Desktop/Nozawa Lab/RealTime-IBI&BP/CNAP
python realtime_capture.py
```

`.venv` があり、今の `python` に依存が入っていない場合は、自動で `.venv/bin/python` に切り替えて続行します。

起動すると最初に AD コンバータの認識確認を行います。

- 認識していれば、そのまま続行して `waiting for active waveform` または記録開始に進みます
- 認識していなければ、その旨を表示して終了します

CNAP の計測開始前は `waiting for active waveform` のままで、CSV の実記録は始まりません。計測が始まって BP waveform が動き出した時点で、自動で記録開始します。計測終了後に波形活動が閾値を下回っても、すぐには止めず、既定で `1.5 秒` 連続して inactive が続いたときだけ `waiting for active waveform` に戻ります。

## 前提

このコードは、次の配線と設定を前提にしています。

- CNAP `Analog Out Reference = -5V to 5V`
- `BP waveform`, `MAP`, `CO` の 3ch を取得
- 自作分圧基板は各 ch とも `10k / (10k + 10k) = 1/2`
- TUADAPIO は `10bit`, `0..1023`

この前提なら変換式は固定です。

- `BP waveform [mmHg] = 500 * raw / 1023`
- `MAP [mmHg] = 500 * raw / 1023`
- `CO [L/min] = 1 + 99 * raw / 1023`

## 既定チャンネル

引数なしの既定値は次です。

- `ch2 = BP waveform`
- `ch1 = MAP`
- `ch0 = CO`

もし配線順が違う場合だけ、次のように index を上書きしてください。

```bash
python realtime_capture.py --bp-wave-index 2 --map-index 1 --co-index 0
```

inactive へ戻るまでの待ち時間を変えたい場合だけ、次を使います。

```bash
python realtime_capture.py --inactive-hold-s 2.0
```

## Analog Out / MAP 固定値の確認

MAP が正しく出ているかは、通常記録の前に必ず全 ch 診断で確認します。

```bash
python realtime_capture.py diagnose --duration 30 --sample-rate-hz 50
```

2026-06-11 の実測では次の状態でした。

```text
ch0 range=86 raw   mean=546.74 raw
ch1 range=4 raw    mean=200.38 raw
ch2 range=222 raw  mean=407.01 raw
ch3 range=6 raw    mean=1019.91 raw
ch4 range=6 raw    mean=1020.28 raw
ch5 range=6 raw    mean=1020.30 raw
```

この結果では `ch2` が BP waveform、`ch1` が MAP 候補です。ただし `ch1` は 30 秒で raw range が 4 しかなく、`500 * raw / 1023` 換算で約 2 mmHg しか動いていません。寒冷昇圧や姿勢変化などで CNAP 画面上の MAP が明らかに変わっているのに `ch1` がこの程度しか動かない場合、ソフト側ではなく CNAP 本体の Analog Out 設定または配線が誤っています。

CNAP 本体側では次を確認します。

- Analog Out の出力割り当てが固定値、test signal、calibration signal ではなく、Mean/MAP または pressure waveform になっていること
- `Analog Out Reference` がこのコードの前提どおり `-5V to 5V` であること
- MAP 用ケーブルが TUADAPIO の `ch1` に入っていること
- GND が CNAP、分圧基板、TUADAPIO で共通になっていること
- CNAP 画面の MAP が変わる操作をしたとき、`diagnose` の `ch1_raw` が同方向に動くこと

判定基準:

- `ch2` は拍動で大きく動く。これは BP waveform。
- MAP 専用 ch は拍動ほど大きくなくてよいが、CNAP 画面の MAP 変化に追従して raw が数十カウント単位で動く必要があります。
- `ch1` が 199..203 付近に張り付く場合、その記録の `Beat Mean [mmHg]`、`ref_MAP`、それ由来の SBP/DBP は評価に使いません。

どうしても CNAP 側 MAP 出力が直せない場合だけ、次のように BP waveform の拍内平均を `Beat Mean` として使えます。

```bash
python realtime_capture.py --mean-source waveform
```

ただしこの場合、BP waveform の DC オフセットが臨床的に正しいことを別途確認する必要があります。DC オフセットが信用できない場合は、PP と相対変化の確認に限定します。

## SYS/DIA 直接出力構成

MAP 出力が固定値になる場合は、CNAP 側の Analog Out を次のように変更して、SYS/DIA を直接読む構成を使います。

- Out1: `BP waveform`
- Out2: `none`
- Out3: `SYS`
- Out4: `DIA`

2026-06-11 の診断では、この設定変更後に AD 側では次のように見えました。

- `ch2 = BP waveform`
- `ch1 = SYS`
- `ch0 = DIA`
- `ch3..5 = 未使用/飽和`

この構成では通常記録を次で実行します。

```bash
python realtime_capture.py \
  --bp-wave-index 2 \
  --sys-index 1 \
  --dia-index 0 \
  --map-index 3 \
  --co-index 4 \
  --mean-source sys-dia \
  --pressure-full-scale-mmhg 250 \
  --activity-min-std-raw 1.0 \
  --activity-min-range-raw 4.0
```

`--pressure-full-scale-mmhg 250` は、SYS/DIA 直接出力で CNAP 画面値に近かった実測設定です。CNAP 画面の SYS/DIA とCSVの `Beat Sys [mmHg]` / `Beat Dia [mmHg]` が一致しない場合は、CNAP画面値に合わせてこの値を調整します。

このモードでは次の値を使います。

- `Beat Sys [mmHg] = SYS ch の拍区間平均`
- `Beat Dia [mmHg] = DIA ch の拍区間平均`
- `Beat Mean [mmHg] = (SYS + 2 * DIA) / 3`
- `Beat PP [mmHg] = SYS - DIA`

## 保存される内容

実行すると、1拍ごとに端末へ次が出ます。

- `BP waveform [mmHg]`
- `MAP [mmHg]`
- `CO [L/min]`
- `Beat Sys [mmHg]`
- `Beat Mean [mmHg]`
- `Beat Dia [mmHg]`
- `Beat Mean Source`
- `Beat PP [mmHg]`
- `Beat HR [bpm]`

CSV には少なくとも次の列が入ります。

- `開始時刻`
- `記録開始時刻`
- `現在時刻`
- `epoch_ns`
- `monotonic_ns`
- `経過時間`
- `計測回数`
- `BP waveform Raw`
- `BP waveform [mmHg]`
- `MAP Raw`
- `MAP [mmHg]`
- `CO Raw`
- `CO [L/min]`
- `Beat Sys [mmHg]`
- `Beat Mean [mmHg]`
- `Beat Dia [mmHg]`
- `Beat Mean Source`
- `Beat PP [mmHg]`
- `Beat HR [bpm]`

保存先は次です。

- `CNAP/captures/<session_id>/<session_id>_beats.csv`
- `CNAP/captures/<session_id>/<session_id>_beats.json`
- `Analysis/Data/pdp/realtime_aux/<session_id>/...`

## 準備

```bash
cd "/Users/nakazawa/Desktop/Nozawa Lab/RealTime-IBI-BP/CNAP"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

## 補足

- 動作周波数はコード内で `100 Hz` 固定です
- 既定では `Beat Mean [mmHg]` は dedicated `MAP` チャンネルの拍区間平均を使います
- `Beat Sys [mmHg]` と `Beat Dia [mmHg]` は `BP waveform` の pulse pressure と `MAP` から再構成しています
- `MAP` と `CO` はその拍区間の平均値を CSV と端末表示に出しています
