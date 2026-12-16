# [AA-14] Profile and Settings

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-14` |
| Route | `/profile`, `/settings` |
| How to get there | Sidebar footer "Profile" and "Settings", or the account menu in the top bar ("Open account menu") |
| Audience | All users |
| Plan or approval needed | None |
| Length | 2-3 minutes |
| Recording file | `AA-14_profile_settings.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-13` / none (batch 4 is unlisted) |
| Code checked | `features/account/ProfileClient.tsx`, `features/account/SettingsClient.tsx`, `components/layout/Topbar.tsx`, `components/layout/Sidebar.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Profile holds your name and contact details and a summary of your account. Settings
holds your password, defaults and notification choices.

**After this video, the viewer can:**

- Update their name and contact details
- Change their password
- Choose which in-app and email notifications they get

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "My Profile": "Full name", "Email" (read only), "Mobile", "Company" | Profile details | "Demo Trader" |
| "Save changes", "Refresh" | Save or reload | |
| "Security summary", "Change password in Settings" | Link to Settings | |
| Stats "Total backtests", "Connected brokers", "Subscription", "Credits" | Account summary | Blur credits |
| Settings "Security": "Current password", "New password", "Confirm new password", "Update password" | Change password (8+ characters) | Show only |
| "Preferences": "Default broker", "Default strategy", "Default timeframe", "Default risk mode" | Defaults | Leave as is |
| "In-app notification preferences" | Toggles, for example "Support replies", "Strategy request updates" | Show |
| "Email Notifications": "Enable email notifications" and types, for example "Backtest result emails", "Login security alerts" | Email choices | Toggle one |
| "Trading safety preferences" | Live trading safety options, for approved accounts | Skip |
| "Save all preferences" | Saves Settings | Click |
| Account menu "Sign out" | Logs out | |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Full name is required" | Enter a name |
| "Current password is required" / "New password must be at least 8 characters" / "Confirm password does not match" | Fix the password fields |
| "Failed to save settings" | Try again; open a ticket if it repeats |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: demo name set
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur "Email", "Mobile", "Credits"
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: do not actually change the demo password on camera. Skip "Trading safety preferences" (restricted feature)

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open the account menu, click "Profile" | "My Profile" | "Your profile and settings are in the account menu and at the bottom of the sidebar." | Title card "Profile and settings" |
| 2 | 0:15-0:45 | Edit "Company", click "Save changes" | "Profile updated successfully" | "Update your name, mobile number and company here. Your email can't be changed from this page." | Blur email |
| 3 | 0:45-1:05 | Hover the stats cards | "Total backtests" ... "Credits" | "Below is a quick summary of your account." | Blur credits |
| 4 | 1:05-1:30 | Click "Change password in Settings" | "Security" card | "To change your password, enter the current one and the new one twice. It needs at least eight characters." | Do not submit |
| 5 | 1:30-2:10 | Scroll to notification sections, toggle "Backtest result emails", "Save all preferences" | "Settings saved successfully" | "Choose which notifications you see in the app and which you get by email, then save." | |
| Last | 2:10-2:25 | Open the account menu, point at "Sign out" | | "Sign out from the account menu when you're done. That's the full tour of AlgoAgentX." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Profile, Password and Notification Settings`
- Chapters: `0:00 Profile`, `1:05 Password`, `1:30 Notifications`
- Thumbnail: headline `Your Settings`, picture: illustration of a settings card

## 6. Reuse

### Clips from this recording

None planned.

### Screenshots for ads

None. These pages show personal data.

### Reel from script

None planned.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No private data is visible in any frame (email, mobile, company)
- [ ] Restricted sections (trading safety, live controls) not explained as normal features

Status is tracked only in `video_guide/README.md`.
