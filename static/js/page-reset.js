// page-reset.js - "Forgot password" (ask for a link) and "Choose a new password"
// (use the link). The token comes in the URL fragment (#token=...), which the
// browser never sends to a server, and it is removed from the address bar at once.

import { api, describeError } from "./api.js";
import { boot } from "./app.js";
import { escapeHtml } from "./format.js";
import { icon } from "./icons.js";

boot();

const form = document.querySelector(".js-reset-form");
const mode = form.dataset.mode;
const errorBox = form.querySelector(".js-error");
const done = form.querySelector(".js-done");
const button = form.querySelector(".js-submit");
const field = (name) => form.elements.namedItem(name);

const token = new URLSearchParams(location.hash.slice(1)).get("token");
if (mode === "reset") history.replaceState(null, "", location.pathname);

function showError(message, el) {
  errorBox.innerHTML = `${icon("alert-octagon")}<span>${escapeHtml(message)}</span>`;
  errorBox.hidden = false;
  if (el) el.focus();
}

if (mode === "reset" && !token) {
  showError("This page needs the link from the email. Ask for a new one on the “Forgot password” page.");
  button.disabled = true;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  errorBox.hidden = true;
  if (mode === "forgot" && !field("login").value.trim()) return showError("Enter your username or email.", field("login"));
  if (mode === "reset") {
    if (field("password").value.length < 8) return showError("The password needs at least 8 characters.", field("password"));
    if (field("password").value !== field("repeat").value) return showError("The two passwords are not the same.", field("repeat"));
  }
  button.classList.add("is-busy");
  button.disabled = true;
  try {
    if (mode === "forgot") {
      const r = await api.forgotPassword(field("login").value.trim());
      done.innerHTML = `${icon("circle-check")}<span>${escapeHtml(r.message)}</span>`;
      done.hidden = false;
      form.querySelectorAll(".field, .js-submit").forEach((el) => { el.hidden = true; });
    } else {
      await api.resetPassword(token, field("password").value);
      sessionStorage.setItem("ocj-flash", "Your password was changed. You are logged in.");
      window.location.href = "/";
    }
  } catch (error) {
    showError(describeError(error), mode === "forgot" ? field("login") : field("password"));
    button.classList.remove("is-busy");
    button.disabled = mode === "reset" && error.code === "invalid_token";
  }
});

(mode === "forgot" ? field("login") : field("password"))?.focus();
