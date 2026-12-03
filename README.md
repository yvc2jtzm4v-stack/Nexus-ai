# NEXUS AI

Mobile-first crypto market intelligence app for Android and iOS.

## Phase 1 scope
- Expo / React Native mobile shell
- FastAPI backend
- CoinDCX public market data: ticker, active markets, market details
- Market overview and top movers
- No exchange credentials, private account access, orders, or live trading in Phase 1

## Architecture
`apps/mobile` -> `services/api` -> CoinDCX public REST API

Phase 1 deliberately uses public endpoints only. CoinDCX documentation states that public market endpoints do not require API credentials. Do not put exchange secrets in the mobile app.

## Run the API
```bash
cd services/api
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```
Open http://127.0.0.1:8000/docs

## Run the mobile app
```bash
cd apps/mobile
npm install
npx expo start
```
Set `EXPO_PUBLIC_API_URL` in `apps/mobile/.env` to the API host reachable from your phone.
For a physical phone, do not use `localhost`; use your computer's LAN IP, e.g. `http://192.168.1.10:8000`.

## Safety gates
- Paper trading only in later phases until backtests and forward paper tests pass.
- Live trading must remain disabled by default.
- Never store CoinDCX API secrets in the app or commit them to Git.
- Add server-side authentication, encrypted secret storage, IP allowlisting, order-size caps, daily loss limits, and a kill switch before any live execution.
