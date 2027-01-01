// The sign-in server sends the browser here. This page holds no login of its own, so it
// hands the one-time answer to the NEX AI tab that began the sign-in, which finishes it.
(() => {
    const message = document.getElementById("connectedMessage");
    const answer = new URLSearchParams(location.search);
    history.replaceState(null, "", location.pathname);
    const state = answer.get("state");
    if (!state || !(answer.get("code") || answer.get("error"))) {
        message.textContent = "There is no sign-in to finish here.";
        return;
    }
    const channel = new BroadcastChannel("nex-app-sign-in");
    const lost = setTimeout(() => {
        message.textContent = "The NEX AI tab that started this sign-in did not answer. Keep it open and signed in, and start again there.";
    }, 60000);
    channel.addEventListener("message", event => {
        if (event.data?.type !== "result" || event.data.state !== state) return;
        clearTimeout(lost);
        channel.close();
        message.textContent = event.data.text;
    });
    channel.postMessage({
        type: "answer", state, code: answer.get("code"), iss: answer.get("iss"), error: answer.get("error"),
    });
})();
