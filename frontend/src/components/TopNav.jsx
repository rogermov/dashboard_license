import React, { useEffect, useRef, useState } from 'react';
import { NavLink, Link } from 'react-router-dom';
import { LogOut, KeyRound, X } from 'lucide-react';
import { useOffboarding } from '../hooks/useOffboarding.jsx';
import { useAuth, APP_NOME } from '../hooks/useAuth.jsx';
import { Notice, Spinner } from './ui.jsx';

const LINKS = [
  { to: '/offboarding', label: 'Offboarding' },
  { to: '/visao-geral', label: 'Visão geral' },
  { to: '/licencas', label: 'Licenças' },
  { to: '/sistemas', label: 'Sistemas' },
];

function ModeToggle() {
  const { config, setMode } = useOffboarding();
  if (!config) return null;
  if (!config.allowed) {
    return <span className="mode-toggle" title="Travado no servidor (OFFBOARDING_ACTIONS_ENABLED=false)">Simulação</span>;
  }
  const on = !!config.enabled;
  const toggle = async () => {
    if (!on && !window.confirm('Ligar o MODO REAL? A partir daqui, "Desativar" altera as contas de verdade no M365, Google e DocuSign.')) return;
    try { await setMode(!on); } catch (e) { window.alert(e.message || 'Não foi possível trocar o modo.'); }
  };
  return (
    <button type="button" role="switch" aria-checked={on} className="mode-toggle" onClick={toggle}
      title={on ? 'Ações alteram contas de verdade. Clique para voltar à simulação.' : 'Nada é alterado nos sistemas. Clique para ligar o modo real.'}>
      <span className="mode-toggle__track" aria-hidden="true" />
      {on ? 'Modo real' : 'Simulação'}
    </button>
  );
}

function TrocarSenha({ onClose }) {
  const { trocarSenha } = useAuth();
  const [f, setF] = useState({ atual: '', nova: '', repete: '' });
  const [erro, setErro] = useState(null);
  const [busy, setBusy] = useState(false);
  const set = k => e => setF(v => ({ ...v, [k]: e.target.value }));
  const ok = f.atual && f.nova.length >= 10 && f.nova === f.repete;
  const salvar = async e => {
    e.preventDefault(); setErro(null); setBusy(true);
    try { await trocarSenha(f.atual, f.nova); }
    catch (err) { setErro(err.message || 'Não foi possível trocar a senha.'); setBusy(false); }
  };
  return (
    <div className="modal-backdrop" onClick={e => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <form className="modal" role="dialog" aria-modal="true" aria-labelledby="senha-title" style={{ width: 'min(420px, 100%)' }} onSubmit={salvar}>
        <div className="modal__head">
          <h2 id="senha-title" className="h2">Trocar senha</h2>
          <button type="button" className="btn btn--ghost btn--sm" onClick={onClose} aria-label="Fechar"><X size={16} /></button>
        </div>
        <div className="modal__body">
          <label className="login__field"><span>Senha atual</span><input className="input" type="password" autoComplete="current-password" value={f.atual} onChange={set('atual')} autoFocus /></label>
          <label className="login__field"><span>Nova senha <small className="muted">(mínimo 10 caracteres)</small></span><input className="input" type="password" autoComplete="new-password" value={f.nova} onChange={set('nova')} /></label>
          <label className="login__field"><span>Repita a nova senha</span><input className="input" type="password" autoComplete="new-password" value={f.repete} onChange={set('repete')} /></label>
          {f.repete && f.nova !== f.repete && <p className="small" style={{ color: 'var(--danger)', margin: '-6px 0 10px' }}>As senhas não são iguais.</p>}
          {erro && <Notice tone="danger">{erro}</Notice>}
          <p className="xs muted" style={{ marginTop: 10 }}>Depois de trocar, você entra de novo com a senha nova.</p>
        </div>
        <div className="modal__foot"><div className="row" style={{ justifyContent: 'flex-end' }}>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancelar</button>
          <button type="submit" className="btn btn--primary" disabled={!ok || busy}>{busy && <Spinner size={14} />}Salvar</button>
        </div></div>
      </form>
    </div>
  );
}

function UserMenu() {
  const { user, logout } = useAuth();
  const [open, setOpen] = useState(false);
  const [senha, setSenha] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return;
    const fora = e => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    const esc = e => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', fora); document.addEventListener('keydown', esc);
    return () => { document.removeEventListener('mousedown', fora); document.removeEventListener('keydown', esc); };
  }, [open]);
  if (!user) return null;
  return (
    <div className="usermenu" ref={ref}>
      <button type="button" className="usermenu__btn" onClick={() => setOpen(o => !o)} aria-haspopup="menu" aria-expanded={open}>
        <span className="usermenu__avatar" aria-hidden="true">{user.slice(0, 1)}</span>{user}
      </button>
      {open && (
        <div className="usermenu__pop" role="menu">
          <div className="usermenu__who">Conectado como<strong>{user}</strong></div>
          <button type="button" role="menuitem" onClick={() => { setOpen(false); setSenha(true); }}><KeyRound size={15} />Trocar senha</button>
          <button type="button" role="menuitem" onClick={logout}><LogOut size={15} />Sair</button>
        </div>
      )}
      {senha && <TrocarSenha onClose={() => setSenha(false)} />}
    </div>
  );
}

export default function TopNav() {
  return (
    <header className="topnav">
      <div className="topnav__inner">
        <Link to="/offboarding" className="topnav__brand">
          <img src="/logo-comporte-branco.png" alt="Grupo Comporte" className="topnav__logo" />
          <span className="topnav__divider" aria-hidden="true" />
          <span>{APP_NOME}</span>
        </Link>
        <nav className="topnav__links" aria-label="Menu principal">
          {LINKS.map(l => (
            <NavLink key={l.to} to={l.to} className={({ isActive }) => 'topnav__link' + (isActive ? ' active' : '')}>{l.label}</NavLink>
          ))}
        </nav>
        <div className="topnav__right"><ModeToggle /><UserMenu /></div>
      </div>
    </header>
  );
}
