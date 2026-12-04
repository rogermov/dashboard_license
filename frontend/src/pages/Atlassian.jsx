import React, { useEffect, useMemo, useState } from 'react';
import { RefreshCw, Download, Search, Clock } from 'lucide-react';
import { api } from '../hooks/api.js';
import { exportCSV } from '../lib/csv.js';
import { Badge, Notice, Skeleton, Spinner, cx } from '../components/ui.jsx';

// Atlassian Cloud (Jira, Confluence, JSM...): quem tem acesso a cada produto e quando usou por
// último. Licença sob demanda = cobra por usuário ativo; quem não usa há N dias é candidato a
// suspender (usuário suspenso não é cobrado). Só leitura: nada é alterado na Atlassian por aqui.
const fmtDia = iso => (iso ? new Date(iso).toLocaleDateString('pt-BR') : 'nunca');
const quando = d => (d === null || d === undefined ? 'nunca usou' : d === 0 ? 'hoje' : d === 1 ? 'ontem' : `há ${d} dias`);

export default function Atlassian() {
  const [st, setSt] = useState(null);
  const [users, setUsers] = useState(null);
  const [error, setError] = useState(null);
  const [syncing, setSyncing] = useState(false);
  const [msg, setMsg] = useState(null);
  const [busca, setBusca] = useState('');
  const [produto, setProduto] = useState('');
  const [situacao, setSituacao] = useState('ativos');

  const load = async () => {
    setError(null);
    try {
      const [s, u] = await Promise.all([api.get('/atlassian/status', { noCache: true }), api.get('/atlassian/users', { noCache: true })]);
      setSt(s); setUsers(u);
    } catch (e) { setError(e.message || 'Erro ao carregar.'); }
  };
  useEffect(() => { load(); }, []);

  const sync = async () => {
    setSyncing(true); setMsg(null);
    try { const r = await api.post('/atlassian/sync', {}); setMsg(r.message); await load(); }
    catch (e) { setError(e.message || 'Falha ao sincronizar.'); }
    finally { setSyncing(false); }
  };

  const dias = st?.sem_uso_dias ?? 90;
  const lista = useMemo(() => (users || []).filter(u => {
    if (situacao === 'ativos' && !((u.ativo && u.products.length) || u.bitbucket)) return false;
    if (situacao === 'sem_uso' && !u.sem_uso) return false;
    if (situacao === 'suspensos' && u.ativo) return false;
    if (situacao === 'bb_pendente' && !u.bb_pendente) return false;
    if (situacao === 'fora_da_org' && !u.fora_da_org) return false;
    if (produto && !u.products.some(p => p.key === produto)) return false;
    const q = busca.trim().toLowerCase();
    return !q || (u.name || '').toLowerCase().includes(q) || (u.email || '').includes(q);
  }), [users, situacao, produto, busca]);

  const exportar = () => exportCSV(lista.map(u => ({
    Nome: u.name, Email: u.email, Situacao: u.ativo ? (u.sem_uso ? `Ativo, sem uso ha ${dias}+ dias` : 'Ativo') : 'Suspenso',
    Produtos: u.products.map(p => `${p.nome} (${fmtDia(p.last_active)})`).join('; '), 'Ultimo uso': fmtDia(u.last_active),
  })), 'atlassian-usuarios.csv');

  if (st && !st.configurado) {
    return <Notice tone="warning">Atlassian não configurado: faltam <strong>ATLASSIAN_ORG_ID</strong> e <strong>ATLASSIAN_API_KEY</strong> no .env do servidor.</Notice>;
  }

  return (
    <div className="stack" style={{ gap: 16 }}>
      <div className="row" style={{ justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 className="h1" style={{ margin: 0 }}>Atlassian</h1>
          <p className="muted small" style={{ margin: '4px 0 0' }}>Jira, Confluence, Jira Service Management e Bitbucket · licença sob demanda (cobra por usuário ativo)
            {st?.sincronizado_em && <> · sincronizado em {st.sincronizado_em.slice(8, 10)}/{st.sincronizado_em.slice(5, 7)} {st.sincronizado_em.slice(11, 16)}</>}</p>
        </div>
        <button type="button" className="btn btn--primary" onClick={sync} disabled={syncing}>{syncing ? <Spinner size={14} /> : <RefreshCw size={14} />}Sincronizar Atlassian</button>
      </div>
      {msg && <Notice tone="success">{msg}</Notice>}
      {st && st.configurado && !st.bitbucket_configurado && <Notice>Bitbucket ainda não conectado: faltam BITBUCKET_WORKSPACE, BITBUCKET_EMAIL e BITBUCKET_API_TOKEN no .env do servidor.</Notice>}
      {st?.erro && <Notice tone="danger">Último sync falhou: {st.erro}</Notice>}
      {error && <Notice tone="danger">{error}</Notice>}
      {!st && !error && <Skeleton rows={4} height={60} />}

      {st && (
        <>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))', gap: 12 }}>
            <div className="card" style={{ padding: 16 }}>
              <div className="small muted">Com acesso ativo</div>
              <div style={{ fontSize: 28, fontWeight: 700 }}>{st.ativos}</div>
              <div className="xs muted">pessoas cobradas hoje (algum produto)</div>
            </div>
            <div className="card" style={{ padding: 16, borderTop: st.sem_uso ? '3px solid var(--priority)' : undefined, cursor: 'pointer' }} onClick={() => setSituacao('sem_uso')}
              role="button" tabIndex={0} onKeyDown={e => { if (e.key === 'Enter') setSituacao('sem_uso'); }}>
              <div className="small muted row" style={{ gap: 6 }}><Clock size={14} />Sem uso há {dias}+ dias</div>
              <div style={{ fontSize: 28, fontWeight: 700, color: st.sem_uso ? 'var(--priority)' : undefined }}>{st.sem_uso}</div>
              <div className="xs muted">ativas e pagas, mas sem usar nenhum produto</div>
            </div>
            {st.bitbucket?.membros > 0 && (
              <div className="card" style={{ padding: 16, borderTop: st.bitbucket.suspensos_na_org ? '3px solid var(--danger)' : undefined, cursor: 'pointer' }} onClick={() => setSituacao('bb_pendente')}
                role="button" tabIndex={0} onKeyDown={e => { if (e.key === 'Enter') setSituacao('bb_pendente'); }}>
                <div className="small muted">Bitbucket · {st.bitbucket.membros} membros</div>
                <div style={{ fontSize: 28, fontWeight: 700, color: st.bitbucket.suspensos_na_org ? 'var(--danger)' : undefined }}>{st.bitbucket.suspensos_na_org}</div>
                <div className="xs muted">suspensos na organização, mas ainda com acesso aos repositórios{st.bitbucket.fora_da_org ? ` · ${st.bitbucket.fora_da_org} contas fora da organização` : ''}</div>
              </div>
            )}
            <div className="card" style={{ padding: 16 }}>
              <div className="small muted">Suspensas</div>
              <div style={{ fontSize: 28, fontWeight: 700 }}>{st.suspensos}</div>
              <div className="xs muted">sem acesso e sem cobrança</div>
            </div>
          </div>

          <div className="card" style={{ padding: 0 }}>
            <div style={{ overflowX: 'auto' }}>
              <table className="table">
                <thead><tr><th>Produto</th><th style={{ textAlign: 'right' }}>Ativos</th><th style={{ textAlign: 'right' }}>Sem uso {dias}+ dias</th><th style={{ textAlign: 'right' }}>Suspensos</th></tr></thead>
                <tbody>
                  {st.produtos.map(p => (
                    <tr key={p.key} style={{ cursor: 'pointer' }} onClick={() => { setProduto(p.key); setSituacao('ativos'); }}>
                      <td>{p.nome}</td>
                      <td className="mono" style={{ textAlign: 'right' }}>{p.ativos}</td>
                      <td className="mono" style={{ textAlign: 'right', color: p.sem_uso ? 'var(--priority)' : undefined }}>{p.sem_uso}</td>
                      <td className="mono muted" style={{ textAlign: 'right' }}>{p.suspensos}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="card" style={{ padding: 0 }}>
            <div className="row" style={{ padding: 12, gap: 8, flexWrap: 'wrap', borderBottom: '1px solid var(--line-soft)' }}>
              <div style={{ position: 'relative', flex: 1, minWidth: 220 }}>
                <Search size={14} style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--subtle)' }} />
                <input className="input" style={{ width: '100%', paddingLeft: 30 }} placeholder="Buscar nome ou e-mail" value={busca} onChange={e => setBusca(e.target.value)} aria-label="Buscar" />
              </div>
              <select className="input" value={situacao} onChange={e => setSituacao(e.target.value)} aria-label="Situação">
                <option value="ativos">Com acesso ativo</option>
                <option value="sem_uso">Sem uso há {dias}+ dias</option>
                <option value="suspensos">Suspensos</option>
                <option value="bb_pendente">Suspensos na org, ainda no Bitbucket</option>
                <option value="fora_da_org">Bitbucket: fora da organização</option>
                <option value="todos">Todos</option>
              </select>
              <select className="input" value={produto} onChange={e => setProduto(e.target.value)} aria-label="Produto">
                <option value="">Todos os produtos</option>
                {(st.produtos || []).map(p => <option key={p.key} value={p.key}>{p.nome}</option>)}
              </select>
              <button type="button" className="btn btn--ghost btn--sm" onClick={exportar} disabled={!lista.length}><Download size={14} />CSV</button>
            </div>
            <div style={{ overflowX: 'auto' }}>
              <table className="table">
                <thead><tr><th>Pessoa</th><th>Situação</th><th>Produtos (último uso)</th><th>Último uso</th></tr></thead>
                <tbody>
                  {!users && <tr><td colSpan={4}><Skeleton rows={5} height={36} /></td></tr>}
                  {users && lista.length === 0 && <tr><td colSpan={4} className="small muted">Ninguém neste filtro.</td></tr>}
                  {lista.map(u => (
                    <tr key={u.account_id}>
                      <td>{u.name || '—'}<div className="mono xs muted">{u.email || 'e-mail não informado pelo Bitbucket'}</div></td>
                      <td>{u.bb_pendente ? <Badge tone="danger">Suspenso, mas ainda no Bitbucket</Badge>
                        : u.fora_da_org ? <Badge tone="info">Só Bitbucket (fora da org)</Badge>
                        : !u.ativo ? <Badge>Suspenso</Badge> : u.sem_uso ? <Badge tone="warning"><Clock size={12} />Sem uso {dias}+ dias</Badge> : <Badge tone="success">Ativo</Badge>}</td>
                      <td className="small">{u.products.length === 0 ? <span className="muted">nenhum produto</span> : u.products.map(p => (
                        <div key={p.key} className={cx(p.sem_uso && u.ativo && 'muted')}>{p.nome} <span className="xs muted">· {p.sem_data ? 'membro do workspace' : quando(p.dias)}</span></div>
                      ))}</td>
                      <td className="small mono">{fmtDia(u.last_active)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
