// WebAuthn: chaves privadas e biometria permanecem no autenticador do dispositivo.
function decode64(value) {
  const padded = value.replace(/-/g, "+").replace(/_/g, "/");
  const binary = atob(padded + "=".repeat((4 - padded.length % 4) % 4));
  return Uint8Array.from(binary, c => c.charCodeAt(0));
}
function encode64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
async function postJson(path, payload = {}) {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": window.passkeyCsrfToken},
    body: JSON.stringify(payload)
  });
  if (!response.ok) throw new Error("Falha na operação (" + response.status + ")");
  return response.json();
}
async function runPasskey(mode) {
  const message = document.getElementById("passkey-status");
  if (!window.PublicKeyCredential || !navigator.credentials) {
    message.textContent = "Seu navegador não oferece suporte a passkeys.";
    return;
  }
  message.textContent = "Aguardando confirmação do dispositivo...";
  try {
    const options = await postJson("/admin/passkeys/" + mode + "/options");
    options.challenge = decode64(options.challenge);
    let result;
    if (mode === "register") {
      options.user.id = decode64(options.user.id);
      options.excludeCredentials = (options.excludeCredentials || []).map(c => ({...c, id: decode64(c.id)}));
      result = await navigator.credentials.create({publicKey: options});
    } else {
      options.allowCredentials = (options.allowCredentials || []).map(c => ({...c, id: decode64(c.id)}));
      result = await navigator.credentials.get({publicKey: options});
    }
    if (!result) throw new Error("Operação cancelada");
    const response = result.response;
    const data = {
      id: result.id, rawId: encode64(result.rawId), type: result.type,
      response: mode === "register" ? {
        clientDataJSON: encode64(response.clientDataJSON),
        attestationObject: encode64(response.attestationObject),
        transports: response.getTransports ? response.getTransports() : []
      } : {
        clientDataJSON: encode64(response.clientDataJSON),
        authenticatorData: encode64(response.authenticatorData),
        signature: encode64(response.signature),
        userHandle: response.userHandle ? encode64(response.userHandle) : null
      },
      clientExtensionResults: result.getClientExtensionResults()
    };
    const verified = await postJson("/admin/passkeys/" + mode + "/verify", data);
    if (mode === "login") window.location.assign(verified.redirect);
    else message.textContent = "Dispositivo cadastrado com sucesso!";
  } catch (err) {
    message.textContent = "Não foi possível concluir. Confira o dispositivo e tente novamente.";
    console.warn("Passkey:", err);
  }
}
