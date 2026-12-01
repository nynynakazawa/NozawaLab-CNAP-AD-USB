# CNAP AUX リアルタイム取得

このディレクトリでは、通常はこれだけで動きます。

```bash
cd "/Users/nakazawa/Desktop/Nozawa_Lab/RealTime-IBI&BP/CNAP"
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

校正ファイルを渡さない場合は、次の比例式で換算します（`--pressure-full-scale-mmhg` の既定は 500）。

- `BP waveform [mmHg] = full_scale * raw / 1023`
- `MAP [mmHg] = full_scale * raw / 1023`
- `CO [L/min] = 1 + 99 * raw / 1023`

**この比例式は CNAP 画面と一致しません。** 理由と対処は次の「校正」を参照してください。

## 校正（必須）

### なぜ必要か

- TUSB-ADAPIO の AD 入力は ±2.5V、オフセットストレートバイナリです（-2.5V=0、0V=512、+2.5V=1023。取扱説明書 p.6）。
- AD の入力抵抗は「10kΩ以上」（同 p.32）しかありません。10k/10k の分圧（出力インピーダンス 5kΩ）に負荷がかかるので、分圧比が 1/2 からずれて**利得が変わります**。
- 利得がずれたときの影響は、0 V の位置で決まります。比例式は「raw 0（-2.5 V。CNAP 側で -5 V）が 0 mmHg」とみなしています。これは 0 V から離れた点なので、分圧比のずれが mmHg では**ゼロ点のずれとしても現れます**。また、未接続の入力が約 1020（+2.5 V 付近）を読むことから、AD の入力負荷は 0 V 以外の電位につながっている可能性があります。その場合は、0 V の位置そのものもずれます。どちらであっても、raw と mmHg の関係は直線のまま保たれるので、直線の傾きと切片をチャンネルごとに測れば補正できます。
- 比例式には切片の項がありません。そのため、full scale をどう選んでも、SYS と DIA の両方を画面に合わせることはできません。2026-06〜07 の sys-dia 記録（full scale 250）では、DIA の中央値が 90〜125 mmHg、PP が 11〜41 mmHg でした。若年健常者の安静時としてはありえない値です。
- BP 波形と SYS/DIA では換算が違います（同じ拍で、波形ピークは raw 約400、SYS は raw 約530）。そのため、チャンネルごとに校正します。

### 校正ファイル

`mmHg = scale * raw + offset` をチャンネルごとに決める JSON です。各チャンネルには `points`（raw と mmHg の組を2点以上。最小二乗で直線を当てる）を書くか、`scale_mmhg_per_raw` と `offset_mmhg` を直接書きます。チャンネル名は `sys`、`dia`、`bp_wave`、`map` です。

- `channel_index`（必須）: その校正を測った TUSB-ADAPIO の入力番号です。記録時の `--sys-index` などと一致しないと、起動も再計算も拒否します。
- `valid_from` / `valid_until`（任意。日付を含む）: その校正を使ってよい記録日の範囲です。範囲外の日付では拒否します。**配線か CNAP の Analog Out 設定を変えたら、そこで期間を区切り、測り直してください。**

```json
{
  "description": "2026-12-01 CNAP 画面値との照合（例。数値は実測で置き換える）",
  "valid_from": "2026-12-01",
  "valid_until": "2027-03-31",
  "channels": {
    "sys": {"channel_index": 1, "points": [{"raw": 452, "mmhg": 98}, {"raw": 530, "mmhg": 121}, {"raw": 601, "mmhg": 142}]},
    "dia": {"channel_index": 0, "points": [{"raw": 360, "mmhg": 61}, {"raw": 410, "mmhg": 74}, {"raw": 455, "mmhg": 86}]}
  }
}
```

上の数値は書式の例です。**そのまま使わないでください。**

### 点の取り方

どちらかの方法で、**血圧の範囲を広く覆う3点以上**を取ります。点が2つだと誤差を確かめられません。3点以上あれば、ログにフィットの最大残差が出ます。

1. **CNAP 画面値と照合する**: 通常記録を走らせながら、寒冷昇圧や握力負荷などで血圧を動かします。CNAP 画面の SYS/DIA と、その時刻の raw を数か所で記録します。raw は、通常記録なら `<session>_raw.csv` の `sys_raw` / `dia_raw`、`diagnose` なら `<id>_raw_channels.csv` の `ch1_raw`（SYS）/ `ch0_raw`（DIA）です（いまの配線の場合）。画面は数拍の平均を表示していることがあるので、値が数秒安定している場面を選びます。
2. **既知の電圧を入れる**: **CNAP のケーブルを分圧基板から外してから**、分圧基板の入力（CNAP ケーブルをつないでいた端子）と GND の間に、電圧計で確かめた直流電圧（例: -4、-2、0、+2、+4 V）を入れます。CNAP の出力をつないだまま電圧を入れてはいけません（電圧源どうしがぶつかります）。`diagnose` で raw を読み、CNAP の各 Analog Out の「mmHg と V の対応」（CNAP の設定画面で確認）を使って電圧を mmHg に直してから、`points` に書きます。

### 補助スクリプト（calibration_helper.py）

画面値と時刻の書き取り、raw 値の取り出し、校正ファイルの作成をまとめて行います。記録プログラムとは別のターミナルで動かします。AD 変換器は使いません。

```bash
# 1. 記録（校正なし）を始める
python realtime_capture.py --session-id calib_YYYYMMDD --bp-wave-index 2 --sys-index 1 --dia-index 0 \
  --map-index 3 --co-index 4 --mean-source sys-dia --activity-min-std-raw 1.0 --activity-min-range-raw 4.0

# 2. 別のターミナルで印を付ける。画面が安定したら Enter、続けて「SYS DIA メモ」を入力
python calibration_helper.py mark --session calib_YYYYMMDD

# 3. 記録を止めたあと、校正ファイルを作る（--check の印は校正に使わず確認に回す）
python calibration_helper.py build --session calib_YYYYMMDD --check 5 --out calibrations/calibration_YYYYMMDD.json

# 4. --calibration を付けて確認の記録を取り、2. と同じく印を付けてから比べる
python calibration_helper.py verify --session calibcheck_YYYYMMDD --calibration calibrations/calibration_YYYYMMDD.json
```

- 印は `captures/<session>/<session>_screen_marks.csv` に保存されます。時刻は Enter を押した瞬間のもので、値を打ち込む時間は含みません。時刻を記録するときは Enter だけを押します（文字を入れると受け付けません）。
- `build` は、各印の前後 2.5 秒（計 5 秒）の raw 値の中央値を使います。次の印は使いません。
  - 5 秒間の幅が 10 count を超える（値が動いている）
  - 前後どちらかの半分でサンプルが 8 割未満、読み取りの欠落がある、波形が止まっていた時間を含む、記録の区切りをまたぐ
  - SYS の raw が DIA の raw 以下（ケーブルの入れ違いか CNAP の出力設定の誤り）
- 次のときは止まります: 印どうしが 5 秒未満しか離れていない（同じ区間を二度数えるので、`--exclude` でどちらかを外す）、記録の時間の外に印がある、記録の JSON がこの生値ファイルのものでない、記録が正常に終わっていない。
- 校正に使える点が 3 個未満のとき、`--check` に指定した確認用の印が判定 OK でないときは、ファイルを書きません。最大残差が 3 mmHg を超えるとき、確認点の差が ±5 mmHg を超えるときも書きませんが、この2つだけは `--force` で外せます。これらの目安は研究室で決めた値です。
- チャンネル番号は記録の JSON から、`valid_from` は使った印のうち最初の日付から、自動で入ります。出力先がすでにあるときは `--overwrite` が必要です。
- `verify` は、校正付きの記録の `Beat Sys/Dia`（印の前後 2.5 秒の中央値）を画面値と比べます。前後に有効な拍が 3 拍以上（印の前と後の両方に）必要で、無効な拍が混ざる印や、生値ストリームで見て波形の停止・読み取りの欠落を含む印は不合格にします。beats CSV が記録の JSON の `beats_csv_sha256` と一致しないときは止まります。`--calibration` に校正ファイルを渡すと、記録に使われたものと同じファイルかをハッシュで確かめます。
- `build` と `verify` が受け付ける記録は、JSON の `status` が `completed` か `terminated:…` のものだけです（`running` や `error` は受け付けません）。

手順の詳細は Obsidian の `RealTime-IBI&BP/CNAP_校正点の測り方_手順書_20261124.md` にあります。

ハードウェア側で直すなら、分圧の後にオペアンプのボルテージフォロワを入れて、AD の入力負荷を切り離します。その場合も校正はやり直します。

### 使い方

```bash
python realtime_capture.py --calibration calibrations/calibration_YYYYMMDD.json \
  --bp-wave-index 2 --sys-index 1 --dia-index 0 --map-index 3 --co-index 4 \
  --mean-source sys-dia --activity-min-std-raw 1.0 --activity-min-range-raw 4.0
```

- `Beat Sys/Dia` に使うチャンネル（sys-dia なら `sys` と `dia`）の校正が欠けていると、起動を拒否します。校正済みと比例式の値が1行に混ざるのを防ぐためです。
- 校正ファイルのパス、SHA-256、各チャンネルの係数は、セッションの JSON の `calibration` に残ります。各チャンネルがどちらの換算かは、JSON の `bp_wave_channel` などの `conversion` にあります。
- CSV の `Beat Pressure Conversion` 列は、`Beat Sys/Mean/Dia/PP` の換算が `calibrated`（校正済み）か `full_scale`（比例式）かを示します。校正していないチャンネル（例: `BP waveform [mmHg]`）は、この列が `calibrated` でも比例式のままです。
- `--calibration` を付けずに起動すると、比例式を使っている旨の警告が出ます。
- スマホと同時に記録するときは、`Analysis/measurement/session.py --cnap-calibration <校正ファイル>` で渡します。起動側は、CNAP が起動時の検査（ロック、AD 変換器、校正ファイル）を通って `[beat] session started_at=` を出すまで待ちます。それまでスマホの記録は始めません。CNAP が起動に失敗したら、スマホ側も止めて終了します。
- 起動側は CNAP を `--take-over` 付きで起動します。前のセッションの CNAP が残っていれば、SIGTERM で止め、ファイルを書き終えるのを待ってから新しい記録を始めます。
- 記録中に CNAP が自分で終了したら（USB が抜けた、など）、起動側は警告を出してセッションを止め、それまでのファイルを保存します。スマホだけで記録が続くことはありません。

### 過去の CSV を校正し直す

```bash
python recalibrate_beats.py --calibration calibrations/calibration_YYYYMMDD.json captures/<session>/<session>_beats.csv
```

- 再計算できるのは `Beat Mean Source = sys-dia` の行だけです。`SYS Raw` / `DIA Raw` から換算し直します。この列は拍平均を整数に丸めた値なので、最大 0.5 count の丸め誤差があります。raw が 0〜1023 の外にある行は値を空にして、`sys-dia-invalid-raw` と書きます。
- それ以外の行（`map`、`waveform`）は、圧力の列をすべて空にして、`<source>-not-recalibrated` と書きます。変換後に `0 < DIA < SYS < 400 mmHg` を満たさない行も、空にして `sys-dia-invalid` と書きます。
- `BP waveform [mmHg]` と `MAP [mmHg]` は、校正があり、しかも記録の JSON（`bp_wave_channel` / `map_channel`）でチャンネル番号を確かめられた場合だけ換算します。それ以外は空にします。校正済みと比例式の値が同じファイルに混ざらないようにするためです。
- `*_calibrated.csv` を入力に渡すと、その旨を表示して飛ばします。やり直すときは、元の `*_beats.csv` に `--overwrite` を付けて渡します。
- `bp_wave` / `map` の校正のチャンネル番号が記録と一致しないときは、その列だけを空にして警告します（SYS/DIA が一致しないときは、ファイルごと拒否します）。
- 出力は一時ファイルに書いてから名前を付け替えます。JSON の `output_csv_sha256` は CSV のハッシュです。JSON が無い `*_calibrated.csv` は、書き出しが途中で止まったものとして扱ってください。
- 常に raw から計算するので、新しい校正で何度やり直しても構いません。
- 元の CSV は変更しません。`<stem>_calibrated.csv` と、条件を記録した JSON を新しく作ります。既にあるときは `--overwrite` が必要です。
- 記録の `<stem>.json` にある SYS/DIA のチャンネル番号が、校正の `channel_index` と一致しないファイルは拒否します。2026-11 より前のロガーは終了時の JSON からチャンネル番号を落としていたので、そのファイルには、配線メモ（`notes`）を確かめたうえで `--assume-sys-index 1 --assume-dia-index 0` のように明示します。
- 記録日が校正の有効期間の外にあるファイルは拒否します。期間を書いていない校正ファイルには、`--allow-undated-calibration` が必要です。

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

`diagnose` は各チャンネルの平均電圧の目安も出します。`adc_V = (raw - 512) * 5 / 1024` は、取扱説明書のオフセットバイナリ定義（512 = 0 V）から求めた AD 入力電圧の公称値です。最大値 1023 は +2.5 V より 1 LSB 低く出ます。`source_V_nominal` は、分圧比 1/2 を仮定した CNAP 側の電圧です。分圧比は負荷でずれるので、どちらも目安です。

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

`--pressure-full-scale-mmhg 250` は、SYS/DIA 直接出力で CNAP 画面値に近かった値です。ただし比例式なので、SYS と DIA を同時には合わせられません。今後は full scale を調整せず、`--calibration` を使ってください（「校正」参照）。

このモードでは次の値を使います。

- `Beat Sys [mmHg] = SYS ch の拍区間平均`
- `Beat Dia [mmHg] = DIA ch の拍区間平均`
- `Beat Mean [mmHg] = (SYS + 2 * DIA) / 3`
- `Beat PP [mmHg] = SYS - DIA`

**タイミングの注意**: CNAP の SYS/DIA 出力は、拍が終わってから更新されます。過去の記録では、ある行の `Beat Sys` が最もよく一致するのは、1つ前の行の波形ピークでした（約1拍の遅れ）。拍単位で比べるときは、`<session>_raw.csv` を使って遅れを確かめてから揃えてください。20秒窓の中央値などで集計する場合は影響が小さいです。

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

拍の区間は「前のピークの次のサンプル〜今のピーク」です。以前は前のピークも含めていたので、`waveform` / `map` モードの `Beat Sys` が2拍のピークのうち大きいほうになっていました。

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
- `記録区間`: 波形が途切れて記録が再開するたびに 1 増えます
- `区間開始時刻`: その区間の記録開始時刻
- `Beat Pressure Conversion`: `Beat Sys/Mean/Dia/PP` の換算。`calibrated` または `full_scale`

`計測回数` と `経過時間` は、最初の記録開始から通しで数えます。以前は、波形が途切れて再開すると 0 に戻っていました。`記録開始時刻` は最初の区間の開始時刻です。

`--mean-source map` では、直近 30 拍の MAP の標準偏差が 0.5 mmHg 未満のとき、MAP 出力が固定値になっているとみなします。そのときは `Beat Sys/Mean/Dia/PP` を空にして、`Beat Mean Source = map-flat` と書きます。判定を始める 10 拍（`--map-flat-min-beats`）がたまるまでは `map-pending` です。10〜29 拍のあいだは、そこまでの拍だけで判定します。拍の履歴は記録区間ごとにリセットします。固定値の MAP から Sys/Dia を作ると、`r(SBP,DBP) = -1` の縮退したデータになるためです。

保存先は次です。

- `CNAP/captures/<session_id>/<session_id>_beats.csv`
- `CNAP/captures/<session_id>/<session_id>_beats.json`
  - 拍ごとの CSV の末尾には、2026-12 から次の列を足しています: `IBI [ms]`、`Wave Max/Min/Mean [mmHg]`（BP 波形チャンネルの、その拍の最大・最小・平均。波形チャンネルを校正していなければ、その目盛りのまま）、`Wave dP/dt max [mmHg/s]`（立ち上がりの最大傾き）、`SV [mL]`（CO / HR。CO 出力の換算は公称値なので、目安です）。既存の列の順は変えていません。
- `CNAP/captures/<session_id>/<session_id>_raw.csv`: 100 Hz の全サンプルの生値（`--no-raw-stream` で無効）。列は `sample_index, epoch_ns, monotonic_ns, recording, segment, ad_timeout, bp_wave_raw, map_raw, co_raw, sys_raw, dia_raw`。役割を割り当てていない AD 入力（いまの配線では ch5）も `ch<番号>_raw` として末尾に残します（2026-12〜）
- `Analysis/Data/pdp/realtime_aux/<session_id>/...`（上の3つの写し）。いったん一時ファイルに写してから名前を付け替えるので、途中で失敗しても、書きかけのファイルが正式な名前で残ることはありません。写しに失敗したときは、ローカルの JSON に `archive_error` が残ります。その場合、Analysis 側はローカルの CSV を使います。

JSON の `status` は、開始時に `running` です。終了時に `completed`（`--duration` 到達か Ctrl+C）、`terminated:SIGTERM`、`terminated:SIGHUP`、`error` のいずれかに書き換わります。SIGTERM・SIGHUP（ターミナルを閉じた場合を含む）・例外で止まっても、CSV と JSON を閉じてから Analysis 側へ写します。

AD 変換器は1つのプロセスしか使えません。`captures/.realtime_capture.lock` で排他します。記録中に別に起動すると（`diagnose` も含む）、使用中と表示して終了し、記録は止めません。止まらなくなった古いプロセスを置き換えるときだけ `--take-over` を付けます。これは相手に SIGTERM を送り、ファイルを書き終えるまで最大 30 秒待ちます。それでも終わらなければ、SIGKILL は送らずにエラーで終了します（PID は再利用されるので、別のプロセスを殺さないため）。表示された PID を `ps -p <pid>` で確かめてから、手で `kill -9` してください。

停止の合図（Ctrl+C、SIGTERM、SIGHUP）は、その場で処理を割り込まずに「止める」フラグを立てるだけです。書きかけの拍の行を書き終えてからループを抜けます。何度送っても同じです（ターミナルの Ctrl+C は起動側と CNAP の両方に届き、起動側もさらに SIGINT を送るため）。本当に固まったときだけ、`kill -9` で止めてください。

A/D の読み取りがタイムアウトしたとき、範囲外（0〜1023 の外）の値が返ったとき、再試行でやっと読めたときは、サンプルが欠けたものとして扱います。その拍を捨て、ピーク追跡をやり直します。捨てた拍の数は JSON に残ります。`gap_invalidated_intervals` は、読み取りの欠落や遅れのために捨てた「途中の拍区間」の数です（欠落1回につき最大1。欠落が長く、その間に何拍あっても1と数えます）。`dropped_incomplete_beats` は、区間のサンプルがそろっていなかった拍の数です。再試行で読めた回数は `ad_recovered_after_retry` に残ります。生値ストリームの `ad_timeout` 列は、0 が通常、1 が読めなかったサンプル、2 が再試行で遅れて読めたサンプル（拍の検出には使っていない）です。

変換後の SYS/DIA が `0 < DIA < SYS < 400 mmHg` を満たさない拍は、値を空にして `Beat Mean Source` を `sys-dia-invalid`（map モードは `map-invalid`、waveform モードは `waveform-invalid`）とします。

## 準備

```bash
cd "/Users/nakazawa/Desktop/Nozawa_Lab/RealTime-IBI&BP/CNAP"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

## 補足

- 動作周波数はコード内で `100 Hz` 固定です
- 既定では `Beat Mean [mmHg]` は dedicated `MAP` チャンネルの拍区間平均を使います
- 既定（`--mean-source map`）では、`Beat Sys [mmHg]` と `Beat Dia [mmHg]` を `BP waveform` の pulse pressure と `MAP` から再構成します。現在の配線では sys-dia を使ってください
- `MAP` と `CO` はその拍区間の平均値を CSV と端末表示に出しています

## テスト

ハードウェアなしで動くテストです。仮想の時計と模擬 AD 変換器を使います。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
