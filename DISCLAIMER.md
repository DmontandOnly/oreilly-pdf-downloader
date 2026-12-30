# Disclaimer & Legal Notice

> **Read this before using this software.**

## 1. Educational & Personal Use Only

This repository provides a **client-side automation tool** designed solely for **personal, private, non-commercial, and educational use** — specifically to help legitimate O'Reilly Learning subscribers format books they already have authorized access to for offline reading and study.

## 2. Active Subscription Required

This tool does **not** bypass paywalls, DRM, authentication, or access controls. It requires your own valid, active O'Reilly Learning account and session cookies. It can only access content that your account is already authorized to read.

## 3. Copyright & Intellectual Property

- All books, text, images, code samples, and other media accessed through O'Reilly Learning remain the sole copyrighted property of their respective authors, publishers, and **O'Reilly Media, Inc.**
- This repository does **not** host, bundle, link to, or distribute any copyrighted books, PDFs, or session credentials.
- Do **not** share, upload, publish, sell, or redistribute any PDFs or chapter files exported with this tool.

## 4. Terms of Service & User Responsibility

Automated downloading or offline archiving may be restricted by O'Reilly's Terms of Service or your institutional/enterprise subscription agreement. You are solely responsible for reviewing and complying with all applicable Terms of Service, institutional policies, and copyright laws in your jurisdiction before using this tool.

The author(s) of this repository do not encourage or condone copyright infringement, piracy, or violations of any platform's Terms of Service.

## 5. Respectful Rate Limiting

Keep `--workers` conservative (default: `2`; recommended: `1–4`). Running excessive parallel workers may place unnecessary load on O'Reilly's servers and could result in rate limiting or account suspension.

## 6. Session Cookie Security & Privacy

Your browser cookies act as a **live authentication token** for your O'Reilly account:

- **Never** commit `cookies.json` or `cookies.txt` to Git, GitHub, or any cloud-shared public folder.
- **Never** share your cookies in screenshots, issue reports, or chat messages.
- This repository uses an allowlist `.gitignore` to help prevent accidental commits of cookie files and PDFs, **but you should always check `git status` before committing.**
- If you accidentally expose your cookies, log out of O'Reilly Learning immediately and sign back in to invalidate the exposed session.

## 7. No Affiliation / Trademark Notice

This is an independent open-source utility and is **not affiliated with, endorsed by, sponsored by, or officially connected to O'Reilly Media, Inc.** All product names, trademarks, and registered trademarks belong to their respective owners.

## 8. "As-Is" Warranty & Limitation of Liability

This software is provided **"AS IS"**, without warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose, or non-infringement. In no event shall the authors or copyright holders be liable for any claim, damages, account restrictions, data loss, or other liability arising from the use or misuse of this software.
