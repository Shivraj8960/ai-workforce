// The operator's privacy policy and terms. The server makes this HTML from Markdown without any raw HTML.
const legalLinks = `<a href="/terms.html" target="_blank" rel="noopener">terms of service</a> and the
    <a href="/privacy.html" target="_blank" rel="noopener">privacy policy</a>`;

async function showLegalText(holder) {
    try {
        const { available, documents } = await api("/legal");
        if (available) holder.innerHTML = documents.find(item => item.kind === holder.dataset.document).html;
        else holder.textContent = "The operator of this server has not published this page yet.";
    } catch {
        holder.textContent = "This page is temporarily unavailable. Please try again.";
    }
}

// On the form for a new account. Without this the server refuses to create one.
async function addLegalConsent(form) {
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
        const { available, version } = await api("/legal");
        if (available) {
            const label = document.createElement("label");
            label.className = "account-check";
            label.innerHTML = `<input type="checkbox" name="accepted_version" required>
                <span>I accept the ${legalLinks.replace("and the", "and have read the")}.</span>`;
            label.querySelector("input").value = version;
            button.before(label);
        }
        button.disabled = false;
    } catch {
        form.parentElement.querySelector(".feedback").textContent = "The server cannot be reached. Reload the page to try again.";
    }
}

// Customers who accepted an older version, or joined before there was one.
async function askLegalConsent() {
    document.getElementById("legalNotice")?.remove();
    let state;  // Stays empty while a tab is unattended. The next sign of life asks again.
    try {
        state = await api("/legal/acceptance", { background: true });
    } catch {
        return;  // Asked again after the next sign-in.
    }
    if (!state?.available || state.accepted_at || !customerSession.active()) return;
    document.getElementById("legalNotice")?.remove();
    const notice = document.createElement("section");
    notice.id = "legalNotice";
    notice.className = "legal-notice";
    notice.setAttribute("aria-label", "Terms and privacy");
    notice.innerHTML = `<p>${state.asked_before ? "We changed our terms or privacy policy." : "We now have terms and a privacy policy."}
        Please read the ${legalLinks}.</p><button type="button">Accept</button><p class="feedback" role="status"></p>`;
    notice.querySelector("button").onclick = async event => {
        event.target.disabled = true;
        try {
            await api("/legal/acceptance", { method: "POST", body: { version: state.version } });
            notice.remove();
        } catch (error) {
            event.target.disabled = false;
            notice.querySelector(".feedback").textContent = error.message;
        }
    };
    document.body.append(notice);
}

const legalText = document.getElementById("legalText");
if (legalText) void showLegalText(legalText);
else window.addEventListener("nex-session", event => {
    if (event.detail.active) {
        if (!document.getElementById("legalNotice")) void askLegalConsent();
    } else document.getElementById("legalNotice")?.remove();
});
