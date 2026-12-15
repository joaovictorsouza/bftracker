import { useEffect, useState, type FormEvent } from "react";
import { useParams } from "react-router-dom";
import { Logo } from "../components/Layout";
import { ErrorBox, Field, Loading, Spinner } from "../components/ui";
import { api } from "../lib/api";
import type { User } from "../lib/types";

export function Invite({ onJoin }: { onJoin: (user: User) => void }) {
  const { token = "" } = useParams();
  const [state, setState] = useState<"checking" | "ok" | "invalid">("checking");
  const [note, setNote] = useState("");
  const [form, setForm] = useState({ username: "", password: "", email: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .get<{ note: string }>(`/invites/${encodeURIComponent(token)}`)
      .then((r) => {
        setNote(r.note);
        setState("ok");
      })
      .catch(() => setState("invalid"));
  }, [token]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const user = await api.post<User>(`/invites/${encodeURIComponent(token)}/accept`, form);
      window.history.replaceState(null, "", "/");
      onJoin(user);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (state === "checking") return <Loading />;
  return (
    <main className="flex min-h-dvh items-center justify-center p-5">
      <div className="card rise w-full max-w-sm p-7 shadow-2xl">
        <div className="mb-1 flex justify-center">
          <Logo />
        </div>
        {state === "invalid" ? (
          <p className="mt-4 text-center text-sm text-muted">
            Este convite não vale mais (já foi usado ou expirou). Peça um novo a quem convidou você.
          </p>
        ) : (
          <>
            <p className="mb-6 text-center text-sm text-muted">
              {note ? `Convite para ${note}. ` : ""}Escolha seu usuário e senha para monitorar ofertas.
            </p>
            <ErrorBox message={error} />
            <form onSubmit={submit} className="space-y-4">
              <Field label="Usuário">
                <input className="field" required minLength={3} autoCapitalize="none" autoComplete="username" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
              </Field>
              <Field label="Senha (8 ou mais caracteres)">
                <input className="field" required minLength={8} type="password" autoComplete="new-password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} />
              </Field>
              <Field label="E-mail para avisos (opcional)">
                <input className="field" type="email" autoComplete="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} />
              </Field>
              <button className="btn-primary w-full" disabled={busy}>
                {busy && <Spinner className="size-4" />} Criar conta
              </button>
            </form>
          </>
        )}
      </div>
    </main>
  );
}
