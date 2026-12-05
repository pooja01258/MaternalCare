# MaternalCare Worker Android APK Wrapper

This directory contains an Android WebView wrapper project for ASHA / ANM field workers that connects to the MaternalCare Flask `/worker` interface.

## Option A: Build APK Automatically via GitHub Actions
1. Push this repository to GitHub.
2. Open the **Actions** tab and run **Build ASHA Worker Android APK**.
3. Download the `maternalcare-worker-debug-apk` artifact (`app-debug.apk`).

## Option B: Build Locally in Android Studio
1. Open `android_worker_app/` in Android Studio.
2. Let Gradle sync Android SDK 34.
3. Click **Build -> Build Bundle(s) / APK(s) -> Build APK(s)**.
4. Install `app/build/outputs/apk/debug/app-debug.apk` on an Android phone or emulator.
5. Tap the gear icon in the top bar of the app to set your Flask server URL (for a phone on the same Wi-Fi, use `http://<laptop-ip>:5000/worker`).

## Option C: Instant Mobile Install (PWA, No Build Needed)
1. Start the Flask app (`python app.py`).
2. Open `http://<laptop-ip>:5000/worker` in Chrome on Android.
3. Tap **Add to Home screen / Install app**.
