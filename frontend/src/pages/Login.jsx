import React, { useState } from 'react';
import { Eye, EyeOff, LogIn, KeyRound, UserX, History } from 'lucide-react';
import { useAuth, APP_NOME } from '../hooks/useAuth.jsx';
import { Spinner } from '../components/ui.jsx';

export function BrandMark({ size = 22 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="var(--brand-on-dark)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6l8-3z" /><path d="M9 12l2 2 4-4" />
    </svg>
  );
}

const PONTOS = [
  [KeyRound, 'Licenças sob controle', 'Quanto a empresa tem, quanto usa e onde há folga — Microsoft 365, Google e DocuSign.'],
  [UserX, 'Desligamento sem acesso esquecido', 'Cruza a planilha do RH com os sistemas e tira o acesso de quem saiu.'],
  [History, 'Tudo registrado', 'Cada ação fica no Histórico, com quem fez e quando, e pode ser desfeita.'],
];

export default function Login() {
  const { login } = useAuth();
  const [usuario, setUsuario] = useState('');
  const [senha, setSenha] = useState('');
  const [ver, setVer] = useState(false);
  const [erro, setErro] = useState(null);
  const [enviando, setEnviando] = useState(false);

  const entrar = async e => {
    e.preventDefault();
    setErro(null); setEnviando(true);
    try { await login(usuario.trim(), senha); }
    catch (err) { setErro(err.message || 'Não foi possível entrar.'); setSenha(''); }
    finally { setEnviando(false); }
  };

  return (
    <div className="login">
      <section className="login__hero" aria-hidden="false">
        <div className="login__brand"><BrandMark size={30} /><span>{APP_NOME}<small>Comporte</small></span></div>
        <div className="login__pitch">
          <h1>Cada pessoa com o acesso certo.<br /><span>E nenhuma licença sobrando.</span></h1>
          <ul>
            {PONTOS.map(([Icon, t, d]) => (
              <li key={t}><Icon size={18} aria-hidden="true" /><div><strong>{t}</strong><p>{d}</p></div></li>
            ))}
          </ul>
        </div>
        <p className="login__foot">Uso interno · Tecnologia da Informação</p>
      </section>

      <section className="login__panel">
        <form className="login__card" onSubmit={entrar} noValidate>
          <div className="login__card-brand"><BrandMark size={26} /></div>
          <h2>Entrar</h2>
          <p className="login__sub">Acesse com seu usuário e senha.</p>

          <label className="login__field">
            <span>Usuário</span>
            <input className="input" autoComplete="username" autoFocus value={usuario} onChange={e => setUsuario(e.target.value)} required />
          </label>
          <label className="login__field">
            <span>Senha</span>
            <div className="login__pwd">
              <input className="input" type={ver ? 'text' : 'password'} autoComplete="current-password" value={senha} onChange={e => setSenha(e.target.value)} required />
              <button type="button" className="login__eye" onClick={() => setVer(v => !v)} aria-label={ver ? 'Ocultar senha' : 'Mostrar senha'}>
                {ver ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </label>

          {erro && <div className="login__erro" role="alert">{erro}</div>}

          <button type="submit" className="btn btn--primary login__btn" disabled={enviando || !usuario.trim() || !senha}>
            {enviando ? <Spinner size={16} /> : <LogIn size={16} />} Entrar
          </button>
          <p className="login__hint">Esqueceu a senha? Fale com o administrador do painel.</p>
        </form>
      </section>
    </div>
  );
}
