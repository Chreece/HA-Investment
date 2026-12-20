# Investments for Android

A standalone, single-portfolio Android app built from the HA Investment Indications branch. It starts with an empty ledger in EUR. No Home Assistant installation, sign-in or API key is required. This preview supports Android 8.0 and later on arm64-v8a and x86_64 with an up-to-date Android System WebView.

## Get started

1. Open **Investments**. Set your reporting currency and language in the upper-right settings. The default language follows Android.
2. Search by name or ticker, select the trading currency and open a match. Record your purchase date, quantity, price, costs and optional custody provider. Recording a purchase or sale only updates the local ledger.
3. Expand a category to see holdings, FIFO lots, fees and realized or unrealized gains. Tap a metric to explore its history. The panel retains its translations. New mobile controls are in English, German and Greek.
4. Open **Indications** from the dashboard. Review the regional notice and both acknowledgements before running an analysis. Choose discovery, current holdings or search results. Enter a contribution, review costs, risk tolerance, horizon, reserves, caps and whole-unit rules, then tap **Analyze**.

Indications uses the original deterministic contribution model, including its identity checks, dated historical inputs and allocation limits. It can leave some or all of the budget unallocated. Existing positions help select or exclude exact matches. The calculation does not rebalance the overall portfolio, forecast returns or place orders. The APK contains no Home Assistant AI Task integration, entity publishing, remote connection settings, source updater or paid API credentials.

## Data and migration

The app holds one local portfolio per Android app installation. Its account file and market archive live in the internal no-backup directory. Clearing app data or uninstalling removes them. There is no ongoing sync with Home Assistant. Anyone who can open the app on your unlocked phone can access the portfolio.

**Settings → Portfolio backup → Export** writes a readable JSON file to the destination you choose. Protect this file and avoid public or shared folders. It contains transactions and settings. Market history can be downloaded again. An import asks you to review the Indications terms on the new device.

**Import portfolio** accepts an app export or a copy of the Home Assistant file `.storage/investment.portfolios` containing a single account. Import requires a fresh portfolio with no holdings, manual expenses or custody providers. Only use your own trusted backup. The file size limit is 16 MiB. Incomplete ledgers, unsupported providers or ambiguous transaction ordering may require correction before import.

If your HA store contains several accounts, run the following command on a trusted machine with an authorized local copy and your exact Home Assistant user ID. Transfer only the resulting JSON to the phone. The command refuses to overwrite an existing destination.

```sh
python3 export_portfolio.py /path/to/investment.portfolios YOUR_HA_USER_ID my-portfolio.json
```

Open the file through **Import portfolio**. Verify your holdings and dates before relying on the copy. A build signed with a different key may require export, uninstall, reinstall and import.

### Connectivity

Search, quotes, historical prices, FX and fresh Indications require access to public market providers. The app contacts Yahoo Finance, Kraken, Frankfurter and Stooq directly. These providers see requests such as searches, instruments, currencies and date ranges. Stored transactions and personal balances stay local unless you export them. Quotes may be delayed or unavailable. The ledger works offline. A missing quote on an open holding suppresses the incomplete total.

## Build from this checkout

Use JDK 17, Android SDK Platform 35, Build Tools 35.0.0, Python 3.12 available as `python3`, and the Gradle wrapper. Set `ANDROID_HOME` to the SDK location. From the android directory on Linux or macOS run

```sh
./gradlew :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

For a distribution build use `./gradlew :app:assembleRelease` and sign the unsigned APK with your own Android signing key. Keep the same signing key for future updates. The preview signing key is not part of this repository.

### Architecture

The APK packages the panel as local assets. A Java Activity opens them at an internal HTTPS origin in a restricted WebView. A private message port connects that panel to the Python runtime embedded with Chaquopy. No local listener or web server is started. Only built-in asset names are served. Android handles HTTPS transport and file selection. The Python adapter enforces a market host allowlist, fixed account, deterministic mode and the existing Voluptuous schemas.

The Gradle task `bundleEngine` runs `prepare.py` to package the shared Python sources, provider adapters and four panel modules from the same checkout. Changes to the Home Assistant panel or command schemas should be tested on Android before distribution. The Android adaptation does not change installed HA files.

### Test locally

```sh
python3 -m pip install pytest voluptuous==0.15.2 tzdata==2026.1 playwright
python3 -m playwright install chromium
python3 prepare.py
python3 -m pytest -q tests
```

The optional Playwright test runs the packaged panel through a message channel with the real local host and synthetic provider responses. Set `CHROMIUM` to an existing Chromium executable to use that binary. Tests exercise consent, progress, fees, ledger persistence, offline valuation, backup isolation, Greek and English mobile layouts, purchase entry and analysis. Run the existing repository test suite separately from the repository root.
