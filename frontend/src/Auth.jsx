
import { useState } from "react";
import {
  Eye,
  EyeOff,
  LockKeyhole,
  Mail,
  ArrowRight,
  ShieldCheck,
  BookOpen,
} from "lucide-react";

export default function Auth({ apiFetch, onAuthenticated }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const emailName = email.trim().split("@")[0].toLowerCase();

  const passwordRules = [
    [password.length >= 12, "At least 12 characters"],
    [/[A-Z]/.test(password), "One uppercase letter"],
    [/[a-z]/.test(password), "One lowercase letter"],
    [/[0-9]/.test(password), "One number"],
    [/[^A-Za-z0-9]/.test(password), "One special character"],
    [
      emailName.length < 4 ||
        !password.toLowerCase().includes(emailName),
      "Must not contain your email username",
    ],
  ];

  async function handleSubmit(event) {
    event.preventDefault();
    setError("");

    if (mode === "register") {
      const rulesPassed = passwordRules
        .slice(0, 5)
        .every(([passed]) => passed);

      const commonPasswords = [
        "password123!",
        "password1234!",
        "password@123",
        "welcome123!",
        "admin123456!",
        "qwerty123456!",
        "iloveyou123!",
        "abc123456789!",
        "123456789abc!",
        "password@1234",
        "welcome@1234",
      ];

      if (!rulesPassed) {
        setError("Please meet all password requirements.");
        return;
      }

      if (commonPasswords.includes(password.toLowerCase())) {
        setError("Please choose a less common password.");
        return;
      }

      if (
        emailName.length >= 4 &&
        password.toLowerCase().includes(emailName)
      ) {
        setError("Password must not contain your email username.");
        return;
      }
    }

    setLoading(true);

    try {
      const response = await apiFetch(
        mode === "login"
          ? "/api/auth/login"
          : "/api/auth/register",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            email: email.trim(),
            password,
          }),
        }
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(data.detail || "Authentication failed.");
      }

      if (!data.access_token || !data.user) {
        throw new Error(
          "The server returned an invalid authentication response."
        );
      }

      onAuthenticated(data);
    } catch (err) {
      setError(err.message || "Could not connect to the server.");
    } finally {
      setLoading(false);
    }
  }

  function switchMode() {
    setMode((current) =>
      current === "login" ? "register" : "login"
    );
    setError("");
    setPassword("");
    setShowPassword(false);
  }

  return (
    <main className="auth-page">
      <section className="auth-card">
        <header className="auth-brand">
          <img
            src="/insightlens-logo.png"
            alt="InsightLens"
            className="brand-logo"
          />
          <span className="auth-brand-caption">
            AI RESEARCH WORKSPACE
          </span>
        </header>

        <div className="auth-intro">
          <div className="auth-product-label">
            <BookOpen size={15} />
            <span>YOUR RESEARCH, ORGANIZED</span>
          </div>

          <h1>
            {mode === "login"
              ? "Welcome to InsightLens."
              : "Create your workspace."}
          </h1>

          <p>
            {mode === "login"
              ? "Sign in to access your research, documents, notes and saved analysis."
              : "Create an InsightLens account to organize and explore your research in one place."}
          </p>
        </div>

        <div className="auth-form-heading">
          <h2>
            {mode === "login"
              ? "Sign in to your account"
              : "Create an account"}
          </h2>
          <p>
            {mode === "login"
              ? "Enter your InsightLens account details."
              : "Use an email address you can access."}
          </p>
        </div>

        <form onSubmit={handleSubmit} className="auth-form">
          <label htmlFor="auth-email">Email address</label>

          <div className="auth-input">
            <Mail size={17} aria-hidden="true" />
            <input
              id="auth-email"
              type="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              placeholder="you@example.com"
              autoComplete="email"
              maxLength={254}
              required
            />
          </div>

          <label htmlFor="auth-password">Password</label>

          <div className="auth-input">
            <LockKeyhole size={17} aria-hidden="true" />
            <input
              id="auth-password"
              type={showPassword ? "text" : "password"}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder={
                mode === "register"
                  ? "Create your InsightLens password"
                  : "Enter your InsightLens password"
              }
              autoComplete={
                mode === "login"
                  ? "current-password"
                  : "new-password"
              }
              minLength={mode === "register" ? 12 : 8}
              maxLength={128}
              required
            />

            <button
              type="button"
              className="auth-password-toggle"
              onClick={() => setShowPassword((value) => !value)}
              aria-label={
                showPassword ? "Hide password" : "Show password"
              }
            >
              {showPassword ? (
                <EyeOff size={17} />
              ) : (
                <Eye size={17} />
              )}
            </button>
          </div>

          {mode === "register" && (
            <div className="password-requirements">
              <p>Password requirements</p>

              {passwordRules.map(([passed, label]) => (
                <div
                  className={
                    passed ? "password-rule passed" : "password-rule"
                  }
                  key={label}
                >
                  <span aria-hidden="true">
                    {passed ? "✓" : "○"}
                  </span>
                  {label}
                </div>
              ))}
            </div>
          )}

          {error && (
            <div className="auth-error" role="alert">
              {error}
            </div>
          )}

          <button
            className="auth-submit"
            type="submit"
            disabled={loading}
          >
            {loading
              ? "Please wait..."
              : mode === "login"
                ? "Sign in to InsightLens"
                : "Create InsightLens account"}

            {!loading && <ArrowRight size={17} />}
          </button>
        </form>

        <div className="auth-switch">
          <span>
            {mode === "login"
              ? "New to InsightLens?"
              : "Already have an account?"}
          </span>

          <button type="button" onClick={switchMode}>
            {mode === "login"
              ? "Create an account"
              : "Sign in"}
          </button>
        </div>

        <section className="auth-trust-panel">
          <div className="auth-trust-heading">
            <ShieldCheck size={17} />
            <strong>Account and privacy information</strong>
          </div>

          <p>
            This form signs you in to your InsightLens account.
            It is not a Google sign-in page or an external account
            verification service.
          </p>

          <p>
            Use the password you created specifically for
            InsightLens. Do not enter your Google or other
            service passwords here.
          </p>
        </section>

        <footer className="auth-footer">
          <strong>InsightLens</strong>
          <span>AI-powered research and learning workspace</span>
        </footer>
      </section>
    </main>
  );
}
