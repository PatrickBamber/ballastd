const POLL_MS = 900;
const FRAGMENT = /^#(sign-in|pair)=([\w-]{16,64})$/;

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function takeSignIn() {
  const found = FRAGMENT.exec(location.hash);
  if (!found) return null;
  history.replaceState(null, "", location.pathname);
  return { id: found[2], phone: found[1] === "pair" };
}

export async function signIn(id, send, show, wanted) {
  const { number, secret } = await send(null, "POST", "sign-in/claim", { id });
  show(`${number.slice(0, 3)} ${number.slice(3)}`);
  while (wanted()) {
    const reply = await send(null, "POST", "sign-in/redeem", { id, secret });
    if (reply.state === "approved") return reply.token;
    await pause(POLL_MS);
  }
  return null;
}
