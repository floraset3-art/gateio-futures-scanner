# Gate.io Futures Scanner

Scanner untuk kontrak Gate.io USDT perpetual. Tidak membuka posisi dan tidak mengirim Telegram.

- Timeframe: 1h, 4h, 8h, 1d (default 4h)
- Memindai kontrak dengan turnover 24 jam tertinggi
- Kategori: BREAKOUT, POSSIBLE_ACCUMULATION, PREPUMP_WATCH, RISK_ALERT, NO_SIGNAL
- Output CSV dan JSON di folder `output/`
- GitHub Actions otomatis setiap 30 menit; hasil disimpan sebagai Artifact

## Jalankan lokal
`python -m pip install -r requirements.txt`
`python main.py`

## Environment
`INTERVAL=4h`, `CANDLE_LIMIT=180`, `TOP_N_VOLUME=80`, `MAX_WORKERS=6`, `OUTPUT_DIR=output`.

## Catatan
CVD yang dipakai adalah proxy CLV x quote turnover, bukan true taker-buy/taker-sell CVD.
Skor hanya filter kandidat, bukan bukti whale accumulation atau jaminan pump. OI dapat berstatus
UNAVAILABLE/INVALID/STALE. Lakukan backtest dan paper trading sebelum keputusan transaksi.
