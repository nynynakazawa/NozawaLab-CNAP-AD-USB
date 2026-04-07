# CNAP AUX リアルタイム取得

このディレクトリでは、通常はこれだけで動きます。

```bash
cd "/Users/nakazawa/Desktop/Nozawa Lab/RealTime-IBI-BP/CNAP"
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

## 保存される内容

実行すると、1拍ごとに端末へ次が出ます。

- `BP waveform [mmHg]`
- `MAP [mmHg]`
- `CO [L/min]`
- `Beat Sys [mmHg]`
- `Beat Mean [mmHg]`
- `Beat Dia [mmHg]`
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
- `Beat Mean [mmHg]` は dedicated `MAP` チャンネルの拍区間平均を使います
- `Beat Sys [mmHg]` と `Beat Dia [mmHg]` は `BP waveform` の pulse pressure と `MAP` から再構成しています
- `MAP` と `CO` はその拍区間の平均値を CSV と端末表示に出しています
