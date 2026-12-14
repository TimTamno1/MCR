# MRC+

Mixed reality capture for Quest, with a phone as the camera.

- **`ios/`**: the MRC+ iPhone app. It streams the camera to the PC over a USB cable or Wi-Fi, and can do the person cut-out on the phone.
- **`windows/`**: the MRC+ PC app. It connects to the game's MRC stream and to the phone, composites the shot and adds a camera delay. Run `windows\MRC+.bat` (needs Python 3). Built-in calibration comes later.
- **`docs/protocol.md`**: the phone → PC stream format.

## Building the iPhone app (no Mac needed)

Every push to `main` that changes `ios/` makes GitHub Actions build the app on a Mac runner, sign it, and upload it to App Store Connect. From there it's installed through **TestFlight**.

Repository secrets (Settings → Secrets and variables → Actions):

| Secret | What |
|---|---|
| `ASC_ISSUER_ID` | App Store Connect → Users and Access → Integrations → Keys: Issuer ID |
| `ASC_KEY_ID` | that key's Key ID |
| `ASC_KEY_P8` | contents of the `AuthKey_XXXX.p8` file (paste the text, or base64 of it) |

The Team ID (36WN9JJ2F5) is set in the workflow file. The API key needs the **Admin** role, so the build can create signing certificates and profiles by itself.

One-time setup in App Store Connect: create the app (**Apps → + → New App**) with bundle ID **`com.mrc.plus`**. If that bundle ID isn't in the list yet, register it first at developer.apple.com → Identifiers → +.
