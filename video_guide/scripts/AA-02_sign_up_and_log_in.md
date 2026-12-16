# [AA-02] Sign Up and Log In

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-02` |
| Route | `/auth/signup`, `/auth/verify-email`, `/auth/login`; also `/auth/forgotpassword` and `/auth/reset-password` |
| How to get there | Landing page "Get Started" or "Start Backtesting Free" (via `/register`), "Sign In" (via `/login`) |
| Audience | New user |
| Plan or approval needed | None |
| Length | 2-3 minutes |
| Recording file | `AA-02_signup_login.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-01` / `AA-03` |
| Code checked | `app/auth/signup/page.tsx`, `app/auth/login/page.tsx`, `app/auth/verify-email/page.tsx`, `app/auth/forgotpassword/page.tsx`, `app/auth/reset-password/page.tsx`, `lib/auth/password-policy.ts`, `app/register/page.tsx`, `app/login/page.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Create an account, verify the email address, sign in, and reset a forgotten password.

**After this video, the viewer can:**

- Create an account and verify the email
- Sign in, with or without "Remember me"
- Reset a forgotten password

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| Sign-up "Full Name" | Optional | Demo Trader |
| "Mobile Number" | Optional | Leave empty |
| "Email Address" | Required, must be valid | A fresh demo inbox `CHECK IN LIVE APP` |
| "Password" | At least 8 characters, one letter and one number, no leading or trailing spaces | Typed off screen |
| "Confirm Password" | Must match | |
| "Create Account" | Creates the account. A verification email is sent when required | Click |
| "or continue with" (Google) | Google sign-in | Do not use in the recording |
| "Already have an account? Sign in" | Goes to log in | |
| Verify page "Email verified" > "Sign in" | Shown after opening the email link | |
| Log in "Email Address", "Password" | Credentials | Demo account |
| "Remember me" | Keeps you signed in longer on this device | Leave off |
| "Forgot password?" | Opens `/auth/forgotpassword` | Show only |
| "Sign In" | Signs in and opens the dashboard | Click |
| "Resend verification email" | Appears when the email is not verified yet | Mention only |
| Forgot page "Send Reset Link", "Back to Login" | Sends reset instructions | Show only |
| Reset page "Reset Password" | Set a new password from the email link | Mention only |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Please enter a valid email" | Check the email address |
| "Password must be at least 8 characters" / "Password must contain at least one letter" / "Password must contain at least one number" | Choose a stronger password |
| "Passwords do not match" | Type the same password twice |
| "Your email address is not verified yet. Open the link we emailed to ..., then sign in." | Open the email link, or click "Resend verification email" |
| "Verification failed" | The link expired or was used. Sign in to request a new one |
| "Invalid email or password" | Check the details, or use "Forgot password?" |

## 3. Before recording

- [ ] Demo data ready: a new demo email inbox that has never been used, plus the existing demo account for the log-in part
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: type the password and email off screen, or blur them; leave "Mobile Number" empty
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed. Password manager pop-ups disabled
- [ ] Microphone test is done
- [ ] I know what not to click: "or continue with" Google (shows a personal Google account)

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:10 | On the landing page, click "Get Started" | Sign-up page "Create Your Account" | "Creating an account takes a minute, and the free plan needs no payment." | Title card "Sign up and log in" |
| 2 | 0:10-0:40 | Type "Demo Trader" in "Full Name", the demo email in "Email Address" | Filled fields | "Add your name if you like. Mobile number is optional. Enter your email address." | Blur the email |
| 3 | 0:40-1:00 | Type the password twice | Masked fields | "Your password needs at least eight characters, with at least one letter and one number." | |
| 4 | 1:00-1:15 | Click "Create Account" | Success message, then the sign-in page | "After you click Create Account, we send you a verification email." | Show the toast |
| 5 | 1:15-1:35 | Open the email (off screen), click the link | "Email verified" | "Open the link in that email. When you see Email verified, your account is ready." | Cut the inbox; show only the result |
| 6 | 1:35-2:00 | Click "Sign in", enter the demo account, click "Sign In" | Dashboard opens | "Now sign in with your email and password. Tick Remember me only on your own computer." | Blur email |
| 7 | 2:00-2:20 | Sign out, click "Forgot password?" | "Forgot Password", "Send Reset Link" | "If you forget your password, click Forgot password, enter your email and we'll send you a reset link." | Do not submit |
| Last | 2:20-2:35 | Click "Back to Login" | Sign-in page | "That's it. If your email isn't verified yet, the sign-in page lets you resend the email. Next: a tour of the dashboard." | End card |

## 5. YouTube details

- Title: `AlgoAgentX: Create Your Account, Verify Email and Log In`
- Chapters: `0:00 Sign up`, `1:00 Verify email`, `1:35 Log in`, `2:00 Forgot password`
- Thumbnail: headline `Start Free in 1 Minute`, picture: illustration of a sign-up card (no real form)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| None planned. This video is reference material | | | |

### Screenshots for ads

None. Auth pages show email fields; they are not used in ads.

### Reel from script

None planned for this video.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit (not applicable)
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame (email, password, Google account)
- [ ] The left panel slogans ("AI-Powered Trading Intelligence", "start trading smarter") are not repeated in the voice-over

Status is tracked only in `video_guide/README.md`.
