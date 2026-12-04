import React, { useEffect, useMemo, useState } from 'react';
import { RefreshCw, Download, Search, Clock, PauseCircle, ExternalLink } from 'lucide-react';
import { api } from '../hooks/api.js';
import { exportCSV } from '../lib/csv.js';
import { Badge, Notice, Skeleton, Spinner, cx } from '../components/ui.jsx';

// Atlassian Cloud (Jira, Confluence, JSM) + Bitbucket: quem tem acesso a cada produto e quando usou
// por último. Licença sob demanda = cobra por usuário ativo; quem não usa há N dias é candidato a
// suspender. Suspender tira o acesso à organização (deixa de ser cobrado), não apaga a conta, e
// pode ser desfeito em Desligamentos → Verificar → Histórico.
const fmtDia = iso => (iso ? new Date(iso).toLocaleDateString('pt-BR') : 'nunca');
const quando = d => (d === null || d === undefined ? 'nunca usou' : d === 0 ? 'hoje' : d === 1 ? 'ontem' : `há ${d} dias`);
// Bitbucket: "uso" = commit ou pull request; fora da janela lida não dá para saber a data exata.
const usoProduto = p => (p.sem_data ? 'membro do workspace'
  : p.key === 'bitbucket' ? (p.dias === null || p.dias === undefined ? `sem commit/PR em ${p.janela || 90}+ dias` : `último commit/PR ${quando(p.dias)}`)
  : quando(p.dias));
const fmtData = iso => (iso ? iso.split('-').reverse().join('/') : '');
const MAX = 25;

export default function Atlassian() {
  const [st, setSt] = useState(null);
  const [users, setUsers] = useState(null);
  const [error, setError] = useState(null);
  const [syncing, setSyncing] = useState(false);
  const [msg, setMsg] = useState(null);
  const [busca, setBusca] = useState('');
  const [produto, setProduto] = useState('');
  const [situacao, setSituacao] = useState('ativos');
  const [sel, setSel] = useState(() => new Set());
  const [confirmar, setConfirmar] = useState(false);
  const [suspendendo, setSuspendendo] = useState(false);
  const [resultado, setResultado] = useState(null);
  const [manter, setManter] = useState(null);       // account_id com o formulário de exceção aberto
  const [prazo, setPrazo] = useState(90);
  const [motivo, setMotivo] = useState('');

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
    if (situacao === 'bb_sem_uso' && !(u.bb_sem_uso && !u.bb_pendente)) return false;
    if (situacao === 'excecoes' && !u.excecao) return false;
    if (produto && !u.products.some(p => p.key === produto)) return false;
    const q = busca.trim().toLowerCase();
    return !q || (u.name || '').toLowerCase().includes(q) || (u.email || '').includes(q);
  }), [users, situacao, produto, busca]);

  const selecionaveis = lista.filter(u => u.pode_suspender);
  const escolhidos = (users || []).filter(u => sel.has(u.account_id));
  const toggle = id => setSel(prev => {
    const n = new Set(prev);
    if (n.has(id)) n.delete(id); else if (n.size < MAX) n.add(id);
    return n;
  });
  const todosMarcados = selecionaveis.length > 0 && selecionaveis.slice(0, MAX).every(u => sel.has(u.account_id));
  const marcarTodos = () => setSel(todosMarcados ? new Set() : new Set(selecionaveis.slice(0, MAX).map(u => u.account_id)));

  const salvarExcecao = async u => {
    try {
      await api.post('/atlassian/excecoes', { account_id: u.account_id, dias: Number(prazo), motivo });
      setManter(null); setMotivo(''); await load();
    } catch (e) { setError(e.message || 'Falha ao salvar a exceção.'); }
  };
  const removerExcecao = async u => {
    try { await api.delete(`/atlassian/excecoes/${encodeURIComponent(u.account_id)}`); await load(); }
    catch (e) { setError(e.message || 'Falha ao remover a exceção.'); }
  };

  const suspender = async () => {
    setSuspendendo(true); setResultado(null);
    try {
      const r = await api.post('/atlassian/suspender', { mode: 'aplicar', account_ids: [...sel] });
      setResultado(r); setSel(new Set()); setConfirmar(false);
      if (!r.simulated) await load();
    } catch (e) { setError(e.message || 'Falha ao suspender.'); }
    finally { setSuspendendo(false); }
  };

  const exportar = () => exportCSV(lista.map(u => ({
    Nome: u.name, Email: u.email,
    Situacao: u.bb_pendente ? 'Suspenso, mas ainda no Bitbucket' : u.fora_da_org ? 'So Bitbucket (fora da org)'
      : u.ativo ? (u.sem_uso ? `Ativo, sem uso ha ${dias}+ dias` : 'Ativo') : 'Suspenso',
    Produtos: u.products.map(p => `${p.nome} (${usoProduto(p)})`).join('; '), 'Ultimo uso': fmtDia(u.last_active),
    Excecao: u.excecao ? `ate ${fmtData(u.excecao.ate)}: ${u.excecao.motivo || ''}` : '',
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
      {resultado && (
        <Notice tone={resultado.errors ? 'warning' : resultado.simulated ? 'info' : 'success'}>
          {resultado.simulated
            ? <>Simulação: nada foi alterado (o modo real está desligado em Desligamentos). Ficou registrado no Histórico.</>
            : <>{resultado.ok} acesso(s) suspenso(s) na Atlassian{resultado.errors ? `, ${resultado.errors} com erro` : ''}. Para desfazer: Desligamentos → Verificar → Histórico.</>}
          {resultado.results.filter(r => r.status === 'erro' || r.status === 'bloqueado').map(r => (
            <div key={r.account_id} className="xs">{r.name || r.email}: {r.detail}</div>
          ))}
        </Notice>
      )}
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
              <div className="xs muted">ativas e pagas, mas sem usar nenhum produto{st.ignorados ? ` · ${st.ignorados} ignorada(s) pela regra` : ''}</div>
            </div>
            {st.bitbucket?.membros > 0 && (
              <div className="card" style={{ padding: 16, borderTop: st.bitbucket.suspensos_na_org ? '3px solid var(--danger)' : undefined, cursor: 'pointer' }}
                onClick={() => setSituacao('bb_pendente')} role="button" tabIndex={0} onKeyDown={e => { if (e.key === 'Enter') setSituacao('bb_pendente'); }}>
                <div className="small muted">Bitbucket · {st.bitbucket.membros} membros</div>
                <div style={{ fontSize: 28, fontWeight: 700, color: st.bitbucket.suspensos_na_org ? 'var(--danger)' : undefined }}>{st.bitbucket.suspensos_na_org}</div>
                <div className="xs muted">suspensos na organização, mas ainda com acesso aos repositórios
                  {st.bitbucket.fora_da_org ? ` · ${st.bitbucket.fora_da_org} contas fora da organização` : ''}
                  {st.bitbucket.uso_lido ? ` · ${st.bitbucket.sem_uso} sem commit/PR há ${dias}+ dias` : ''}</div>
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
                <option value="bb_sem_uso">Bitbucket: sem commit/PR há {dias}+ dias</option>
                <option value="excecoes">Exceções com prazo</option>
                <option value="todos">Todos</option>
              </select>
              <select className="input" value={produto} onChange={e => setProduto(e.target.value)} aria-label="Produto">
                <option value="">Todos os produtos</option>
                {(st.produtos || []).map(p => <option key={p.key} value={p.key}>{p.nome}</option>)}
              </select>
              <button type="button" className="btn btn--ghost btn--sm" onClick={exportar} disabled={!lista.length}><Download size={14} />CSV</button>
            </div>

            {situacao === 'bb_pendente' && st.bitbucket_workspace && lista.length > 0 && (
              <div className="row" style={{ padding: 12, gap: 12, flexWrap: 'wrap', justifyContent: 'space-between', background: 'var(--surface-2)', borderBottom: '1px solid var(--line-soft)' }}>
                <span className="small" style={{ flex: 1, minWidth: 260 }}>
                  Saíram da organização, mas ainda acessam os repositórios. A API do Bitbucket não permite remover membros:
                  remova no Bitbucket (Gerenciamento de usuários → <em>Remover do workspace</em>). O próximo sync confirma e tira daqui.
                </span>
                <a className="btn btn--danger btn--sm" href={`https://bitbucket.org/${encodeURIComponent(st.bitbucket_workspace)}/workspace/settings/user-directory`}
                  target="_blank" rel="noopener noreferrer"><ExternalLink size={14} />Abrir Bitbucket para remover</a>
              </div>
            )}

            {sel.size > 0 && (
              <div className="row" style={{ padding: 12, gap: 8, flexWrap: 'wrap', background: 'var(--surface-2)', borderBottom: '1px solid var(--line-soft)' }}>
                {!confirmar ? (
                  <>
                    <span className="small"><strong>{sel.size}</strong> selecionada(s){sel.size >= MAX ? ` (máximo ${MAX} por vez)` : ''}</span>
                    <button type="button" className="btn btn--danger btn--sm" onClick={() => setConfirmar(true)}><PauseCircle size={14} />Suspender acesso</button>
                    <button type="button" className="btn btn--ghost btn--sm" onClick={() => setSel(new Set())}>Limpar</button>
                  </>
                ) : (
                  <>
                    <span className="small">
                      Suspender o acesso de <strong>{escolhidos.length}</strong> pessoa(s) a todos os produtos Atlassian?
                      Deixam de ser cobradas; a conta e o histórico ficam. {!st.acoes_ligadas && <em>(modo real desligado: vai só simular)</em>}
                    </span>
                    <button type="button" className="btn btn--danger btn--sm" onClick={suspender} disabled={suspendendo}>
                      {suspendendo ? <Spinner size={14} /> : <PauseCircle size={14} />}Confirmar
                    </button>
                    <button type="button" className="btn btn--ghost btn--sm" onClick={() => setConfirmar(false)} disabled={suspendendo}>Cancelar</button>
                  </>
                )}
              </div>
            )}

            <div style={{ overflowX: 'auto' }}>
              <table className="table">
                <thead><tr>
                  <th style={{ width: 32 }}>
                    <input type="checkbox" aria-label="Selecionar todos que podem ser suspensos" checked={todosMarcados} onChange={marcarTodos} disabled={!selecionaveis.length} />
                  </th>
                  <th>Pessoa</th><th>Situação</th><th>Produtos (último uso)</th><th>Último uso</th>
                </tr></thead>
                <tbody>
                  {!users && <tr><td colSpan={5}><Skeleton rows={5} height={36} /></td></tr>}
                  {users && lista.length === 0 && <tr><td colSpan={5} className="small muted">Ninguém neste filtro.</td></tr>}
                  {lista.map(u => (
                    <tr key={u.account_id}>
                      <td>{u.pode_suspender && (
                        <input type="checkbox" aria-label={`Selecionar ${u.name || u.email}`} checked={sel.has(u.account_id)} onChange={() => toggle(u.account_id)} />
                      )}</td>
                      <td>{u.name || '—'}<div className="mono xs muted">{u.email || 'e-mail não informado pelo Bitbucket'}</div></td>
                      <td>
                        {u.excecao ? <Badge tone="info" title={u.excecao.motivo || ''}>Exceção até {fmtData(u.excecao.ate)}</Badge>
                        : u.ignorado ? <Badge title="Regra ATLASSIAN_IGNORAR: não entra em sem uso, alertas nem suspensão">Ignorado (regra)</Badge>
                        : u.bb_pendente ? <Badge tone="danger">Suspenso, mas ainda no Bitbucket</Badge>
                        : u.fora_da_org ? <Badge tone="info">Só Bitbucket (fora da org)</Badge>
                        : !u.ativo ? <Badge>Suspenso</Badge>
                        : u.sem_uso ? <Badge tone="warning"><Clock size={12} />Sem uso {dias}+ dias</Badge>
                        : <Badge tone="success">Ativo</Badge>}
                        {u.bb_sem_uso && !u.bb_pendente && !u.ignorado && !u.sem_uso && <div style={{ marginTop: 4 }}><Badge tone="warning"><Clock size={12} />Bitbucket sem commit/PR {dias}+ dias</Badge></div>}
                        {u.excecao?.motivo && <div className="xs muted">{u.excecao.motivo}</div>}
                        {u.bb_pendente && Array.isArray(u.bb_acesso) && u.bb_acesso.length > 0 && (
                          <div className="xs" style={{ color: 'var(--danger)', marginTop: 4 }} title={u.bb_acesso.map(a => `${a.repo} (${a.permissao})`).join('\n')}>
                            tem permissão em {u.bb_acesso.length} repositório(s). Se o Remover não funcionar, tire essas permissões em User groups → View access e remova de novo
                          </div>
                        )}
                        {manter === u.account_id ? (
                          <div className="row" style={{ gap: 6, marginTop: 6, flexWrap: 'wrap' }}>
                            <select className="input" value={prazo} onChange={e => setPrazo(e.target.value)} aria-label="Prazo da exceção" style={{ height: 28 }}>
                              <option value={30}>30 dias</option><option value={90}>90 dias</option><option value={180}>180 dias</option><option value={365}>1 ano</option>
                            </select>
                            <input className="input" placeholder="Motivo (ex.: dev, usa só o Bitbucket)" value={motivo} onChange={e => setMotivo(e.target.value)} style={{ height: 28, minWidth: 200 }} aria-label="Motivo" />
                            <button type="button" className="btn btn--primary btn--sm" onClick={() => salvarExcecao(u)}>Salvar</button>
                            <button type="button" className="btn btn--ghost btn--sm" onClick={() => setManter(null)}>Cancelar</button>
                          </div>
                        ) : u.excecao ? (
                          <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 4 }} onClick={() => removerExcecao(u)}>Remover exceção</button>
                        ) : !u.ignorado && (u.bb_pendente || u.bb_sem_uso || u.sem_uso) ? (
                          <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 4 }} onClick={() => { setManter(u.account_id); setMotivo(''); setPrazo(90); }}>Manter (exceção com prazo)</button>
                        ) : null}
                      </td>
                      <td className="small">{u.products.length === 0 ? <span className="muted">nenhum produto</span> : u.products.map(p => (
                        <div key={p.key} className={cx(p.sem_uso && u.ativo && 'muted')}>{p.nome} <span className="xs muted">· {usoProduto(p)}</span></div>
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
