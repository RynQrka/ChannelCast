#!/usr/bin/env python3
"""
make_sessions.py

Interactive helper to manually generate and save session files for:
  1. Telegram Userbot (Pyrogram .session)
  2. Instagram Client (Instaloader session file)

Uses values defined in your .env file automatically.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Ensure dotenv is loaded
load_dotenv()


def main():
    print("====================================================")
    print("           ChannelCast Session Generator            ")
    print("====================================================\n")
    print("Select which session you would like to generate:\n")
    print("  [1] Telegram Userbot Session (Pyrogram)")
    print("  [2] Instagram Scraper Session (Instaloader)")
    print("  [3] Both sessions")
    print("  [4] Exit\n")

    choice = input("Enter choice (1-4): ").strip()

    # Ensure sessions directory exists
    Path("sessions").mkdir(exist_ok=True)

    if choice == "1":
        generate_telegram_session()
    elif choice == "2":
        generate_instagram_session()
    elif choice == "3":
        generate_telegram_session()
        print("\n----------------------------------------------------\n")
        generate_instagram_session()
    else:
        print("Exiting.")


def generate_telegram_session():
    print("\n--- Generating Telegram Userbot Session ---")

    api_id = os.getenv("PYROGRAM_API_ID")
    api_hash = os.getenv("PYROGRAM_API_HASH")
    session_name = os.getenv("PYROGRAM_SESSION_NAME", "channelcast_userbot")

    if not api_id or not api_hash:
        print("❌ Error: PYROGRAM_API_ID or PYROGRAM_API_HASH is missing from .env!")
        return

    session_path = f"sessions/{session_name}"
    print(f"Target Session Path: {session_path}.session")

    try:
        from pyrogram import Client

        # Instantiate client
        client = Client(
            name=session_path,
            api_id=int(api_id),
            api_hash=api_hash,
        )

        print("\n👉 A terminal prompt will ask for your phone number (+country_code...)")
        print("👉 Then it will ask for the verification code sent to your Telegram app.")
        print("👉 If you have Two-Step Verification active, it will ask for your password.")

        client.start()
        me = client.get_me()
        client.stop()

        print(f"\n✅ Success! Logged in as: @{me.username or me.id}")
        print(f"Session file saved successfully at: {session_path}.session")

    except ImportError:
        print("❌ Error: Pyrogram is not installed! Run 'uv sync' or 'pip install pyrogram' first.")
    except Exception as exc:
        print(f"❌ Error generating Telegram session: {exc}")


def generate_instagram_session():
    print("\n--- Generating Instagram Scraper Session ---")

    username = os.getenv("INSTALOADER_USERNAME")
    session_file = os.getenv("INSTALOADER_SESSION_FILE", "sessions/instaloader.session")

    if not username:
        print("❌ Error: INSTALOADER_USERNAME is missing from .env!")
        return

    print(f"Instagram Account  : {username}")
    print(f"Target Session Path: {session_file}")

    password = input(f"Enter password for Instagram user '{username}': ").strip()
    if not password:
        print("❌ Error: Password cannot be empty!")
        return

    try:
        import instaloader

        loader = instaloader.Instaloader()
        print("\nLogging in to Instagram...")

        try:
            # First try a regular login
            loader.login(username, password)
        except instaloader.exceptions.TwoFactorAuthRequiredException:
            print("\n🔐 Two-Factor Authentication (2FA) is enabled on this account!")
            code = input("Enter your 2FA verification code: ").strip()
            loader.two_factor_login(code)

        # Save session file to custom target path
        session_path = Path(session_file)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        loader.save_session_to_file(str(session_path))

        print(f"\n✅ Success! Logged in successfully.")
        print(f"Session file saved successfully at: {session_path.resolve()}")

    except ImportError:
        print("❌ Error: Instaloader is not installed! Run 'uv sync' or 'pip install instaloader' first.")
    except Exception as exc:
        print(f"❌ Error generating Instagram session: {exc}")
        print("\n💡 TIP: If Instagram blocks your login, make sure your residential proxies are configured properly in .env.")


if __name__ == "__main__":
    main()
