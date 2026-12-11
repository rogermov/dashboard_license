import React, { useEffect, useMemo, useState } from 'react';
import { RefreshCw, Download, Search, Clock, PauseCircle, ExternalLink, Copy, CheckCircle2, ListChecks, History, ArrowLeft } from 'lucide-react';
import { api } from '../hooks/api.js';
import { exportCSV } from '../lib/csv.js';
import { Badge, Notice, Segmented, Skeleton, Spinner, cx } from '../components/ui.jsx';

// Atlassian Cloud e Bitbucket em duas visões separadas, porque são assuntos diferentes:
// - Jira / Confluence (organização): cobrança sob demanda; quem não usa há N dias é suspenso pelo
//   painel (tira Jira, JSM, Confluence... e NÃO mexe no Bitbucket). Desfazer: Desligamentos → Histórico.
// - Bitbucket (workspace separado): uso = commit ou pull request; a remoção é feita no próprio Bitbucket.
// A exceção com prazo vale para o lado em que foi criada.
const fmtDia = iso => (iso ? new Date(iso).toLocaleDateString('pt-BR') : 'nunca');
const quando = d => (d === null || d === undefined ? 'nunca usou' : d === 0 ? 'hoje' : d === 1 ? 'ontem' : `há ${d} dias`);
const fmtData = iso => (iso ? iso.split('-').reverse().join('/') : '');
const MAX = 25;      // suspensões por vez no Jira/Confluence
const MAX_BB = 100;  // marcações de remoção por vez no Bitbucket
const emailDe = u => u.email || u.email_commit || '';
const candidatoBB = u => (u.bb_pendente || u.bb_sem_uso) && !u.ignorado_bb;

const atlProds = u => u.products.filter(p => p.key !== 'bitbucket');
const bbProd = u => u.products.find(p => p.key === 'bitbucket');
const ultimo = prods => prods.map(p => p.last_active).filter(Boolean).sort().pop() || null;
const usoBB = (p, dias) => (!p || p.sem_data ? 'não lido'
  : p.dias === null || p.dias === undefined ? `nenhuma em ${p.janela || dias}+ dias` : quando(p.dias));
const TIPO = { commit: 'Commit', pr: 'Abriu PR', revisao: 'Revisou PR', aprovacao: 'Aprovou PR' };
const PERM = { admin: 'admin', write: 'escrita', read: 'leitura' };
const ESTADO_PR = { OPEN: 'aberto', MERGED: 'mesclado', DECLINED: 'recusado', SUPERSEDED: 'substituído' };
const diasDesde = iso => (iso ? Math.floor((Date.now() - new Date(iso)) / 86400000) : null);
// Último commit e último PR de quem foi removido: a justificativa ("parado há X dias, último trabalho foi este").
function Evidencia({ ev }) {
  if (!ev) return <span className="xs muted">procurando no próximo sync</span>;
  const { commit: c, pr } = ev;
  if (!c && !pr) return <span className="xs muted" title="A busca olha os commits ligados à conta ou ao e-mail dela e os PRs abertos por ela. Commits feitos com outro e-mail (ex.: pessoal) não aparecem.">
    nenhum commit ou PR ligado à conta{ev.busca_completa ? '' : ' (busca parcial)'}</span>;
  return (
    <div className="stack" style={{ gap: 6 }}>
      {c && <div><strong>Commit</strong> {fmtDia(c.quando)} <span className="muted">({diasDesde(c.quando)} dias)</span> · <span className="mono">{c.repo}</span>
        {c.link && <> · <a href={c.link} target="_blank" rel="noopener noreferrer" className="mono">{(c.hash || '').slice(0, 7)} <ExternalLink size={11} /></a></>}
        {c.mensagem && <div className="xs muted">“{c.mensagem}”</div>}</div>}
      {pr && <div><strong>PR #{pr.id}</strong> {fmtDia(pr.quando)} <span className="muted">({diasDesde(pr.quando)} dias · {ESTADO_PR[pr.estado] || pr.estado})</span> · <span className="mono">{pr.repo}</span>
        {pr.link && <> · <a href={pr.link} target="_blank" rel="noopener noreferrer">abrir <ExternalLink size={11} /></a></>}
        {pr.titulo && <div className="xs muted">“{pr.titulo}”</div>}</div>}
    </div>
  );
}
const resumoPerm = ps => ['admin', 'write', 'read'].map(k => [k, ps.filter(a => a.permissao === k).length])
  .filter(([, n]) => n).map(([k, n]) => `${PERM[k]} ${n}`).join(', ');
const resumoBB = c => (!c ? '' : [[c.commits, 'commit', 'commits'], [c.prs, 'PR aberto', 'PRs abertos'], [c.revisoes, 'revisão', 'revisões'], [c.aprovacoes, 'aprovação', 'aprovações']]
  .filter(([n]) => n).map(([n, um, varios]) => `${n} ${n === 1 ? um : varios}`).join(' · '));

const FILTROS = {
  atl: [['ativos', 'Com acesso ativo'], ['sem_uso', 'Sem uso'], ['suspensos', 'Suspensos'], ['excecoes', 'Exceções com prazo'], ['todos', 'Todos']],
  bb: [['remover', 'Remoção guiada'], ['removidos', 'Removidos (histórico)'], ['membros', 'Todos os membros'], ['sem_uso', 'Sem atividade'], ['pendentes', 'Desligados (RH)'], ['jira_suspenso', 'Jira suspenso'], ['fora_da_org', 'Fora da organização'], ['excecoes', 'Exceções com prazo']],
};

export default function Atlassian() {
  const [st, setSt] = useState(null);
  const [users, setUsers] = useState(null);
  const [error, setError] = useState(null);
  const [syncing, setSyncing] = useState(false);
  const [msg, setMsg] = useState(null);
  const [visao, setVisao] = useState('atl');            // atl | bb
  const [busca, setBusca] = useState('');
  const [produto, setProduto] = useState('');
  const [situacao, setSituacao] = useState('ativos');
  const [sel, setSel] = useState(() => new Set());
  const [confirmar, setConfirmar] = useState(false);
  const [suspendendo, setSuspendendo] = useState(false);
  const [resultado, setResultado] = useState(null);
  const [manter, setManter] = useState(null);           // account_id com o formulário de exceção aberto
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

  const trocarVisao = v => { setVisao(v); setSituacao(v === 'atl' ? 'ativos' : 'membros'); setProduto(''); setSel(new Set()); setConfirmar(false); setManter(null); };

  const dias = st?.sem_uso_dias ?? 90;
  const bb = st?.bitbucket || {};

  const lista = useMemo(() => (users || []).filter(u => {
    if (visao === 'atl') {
      if (!atlProds(u).length) return false;
      if (situacao === 'ativos' && !u.ativo) return false;
      if (situacao === 'sem_uso' && !u.sem_uso) return false;
      if (situacao === 'suspensos' && u.ativo) return false;
      if (situacao === 'excecoes' && !u.excecao_atl) return false;
      if (produto && !u.products.some(p => p.key === produto)) return false;
    } else {
      if (!u.bitbucket) return false;
      if (situacao === 'remover' && !(candidatoBB(u) || u.bb_remocao)) return false;
      if (situacao === 'sem_uso' && !(u.bb_sem_uso && !u.bb_pendente)) return false;
      if (situacao === 'pendentes' && !u.bb_pendente) return false;
      if (situacao === 'jira_suspenso' && !u.atl_suspenso) return false;
      if (situacao === 'fora_da_org' && !u.fora_da_org) return false;
      if (situacao === 'excecoes' && !u.excecao_bb) return false;
    }
    const q = busca.trim().toLowerCase();
    return !q || (u.name || '').toLowerCase().includes(q) || emailDe(u).includes(q);
  }), [users, visao, situacao, produto, busca]);

  const remocaoGuiada = visao === 'bb' && situacao === 'remover';
  const lim = visao === 'atl' ? MAX : MAX_BB;
  const selecionaveis = visao === 'atl' ? lista.filter(u => u.pode_suspender) : remocaoGuiada ? lista.filter(u => !u.bb_remocao) : [];
  const escolhidos = (users || []).filter(u => sel.has(u.account_id));
  const toggle = id => setSel(prev => {
    const n = new Set(prev);
    if (n.has(id)) n.delete(id); else if (n.size < lim) n.add(id);
    return n;
  });
  const todosMarcados = selecionaveis.length > 0 && selecionaveis.slice(0, lim).every(u => sel.has(u.account_id));
  const marcarTodos = () => setSel(todosMarcados ? new Set() : new Set(selecionaveis.slice(0, lim).map(u => u.account_id)));

  const escopo = visao === 'atl' ? 'atlassian' : 'bitbucket';
  const salvarExcecao = async u => {
    try {
      await api.post('/atlassian/excecoes', { account_id: u.account_id, escopo, dias: Number(prazo), motivo });
      setManter(null); setMotivo(''); await load();
    } catch (e) { setError(e.message || 'Falha ao salvar a exceção.'); }
  };
  const removerExcecao = async u => {
    try { await api.delete(`/atlassian/excecoes/${encodeURIComponent(u.account_id)}?escopo=${escopo}`); await load(); }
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

  const [copiado, setCopiado] = useState(null);
  const copiar = async (u, txt) => {
    try { await navigator.clipboard.writeText(txt); setCopiado(u.account_id); setTimeout(() => setCopiado(c => (c === u.account_id ? null : c)), 1500); } catch { /* sem clipboard */ }
  };
  const marcarRemovidos = async ids => {
    try {
      const r = await api.post('/bitbucket/remocoes', { account_ids: ids });
      setMsg(`${r.marcados} pessoa(s) marcada(s) como removida(s) no Bitbucket. O próximo sync confirma quem saiu mesmo.`);
      setSel(new Set()); await load();
    } catch (e) { setError(e.message || 'Falha ao marcar.'); }
  };
  const desmarcar = async u => {
    try { await api.delete(`/bitbucket/remocoes/${encodeURIComponent(u.account_id)}`); await load(); }
    catch (e) { setError(e.message || 'Falha ao desfazer.'); }
  };

  // Uma linha por pessoa x repositório: guarda o que cada um tinha antes de sair do Bitbucket.
  const exportarHistorico = () => exportCSV((st.bb_remocao?.confirmadas || []).flatMap(r => {
    const base = { Pessoa: r.nome || '', Email: r.email || '', 'Marcado em': fmtDia(r.marcado_em?.replace(' ', 'T') + 'Z'),
      'Confirmado em': fmtDia(r.confirmado_em?.replace(' ', 'T') + 'Z'), Por: r.marcado_por || '',
      Papel: r.papel === 'collaborator' ? 'Colaborador' : r.papel === 'owner' ? 'Admin' : r.papel ? 'Membro' : '',
      'Ultimo commit': r.evidencia?.commit ? fmtDia(r.evidencia.commit.quando) : '', 'Commit repositorio': r.evidencia?.commit?.repo || '',
      'Commit mensagem': r.evidencia?.commit?.mensagem || '', 'Commit link': r.evidencia?.commit?.link || '',
      'Ultimo PR': r.evidencia?.pr ? fmtDia(r.evidencia.pr.quando) : '', 'PR numero': r.evidencia?.pr?.id || '', 'PR repositorio': r.evidencia?.pr?.repo || '',
      'PR titulo': r.evidencia?.pr?.titulo || '', 'PR estado': ESTADO_PR[r.evidencia?.pr?.estado] || '', 'PR link': r.evidencia?.pr?.link || '' };
    return r.permissoes?.length ? r.permissoes.map(a => ({ ...base, Repositorio: a.full_name || a.repo, Permissao: PERM[a.permissao] || a.permissao }))
      : [{ ...base, Repositorio: '(nao registrado)', Permissao: '' }];
  }), `bitbucket-removidos-${new Date().toISOString().slice(0, 10)}.csv`);

  const exportar = () => exportCSV(lista.map(u => (visao === 'atl' ? {
    Nome: u.name, Email: u.email,
    Situacao: !u.ativo ? 'Suspenso' : u.sem_uso ? `Ativo, sem uso ha ${dias}+ dias` : 'Ativo',
    Produtos: atlProds(u).map(p => `${p.nome} (${fmtDia(p.last_active)})`).join('; '), 'Ultimo uso': fmtDia(ultimo(atlProds(u))),
    Excecao: u.excecao_atl ? `ate ${fmtData(u.excecao_atl.ate)}: ${u.excecao_atl.motivo || ''}` : '',
  } : {
    Nome: u.name, Email: u.email || (u.email_commit ? `${u.email_commit} (visto em commit)` : '(fora da organizacao)'),
    Situacao: u.bb_remocao ? (u.bb_remocao.ainda_aparece ? 'Marcado como removido, ainda aparece' : 'Marcado como removido, aguardando sync') : u.bb_pendente ? 'Desligado (RH), ainda no Bitbucket' : u.bb_sem_uso ? `Sem atividade ha ${dias}+ dias` : 'Em uso',
    'Ultima atividade': usoBB(bbProd(u), dias),
    'Ultima vez (qualquer data)': u.bb_ultima?.quando ? `${TIPO[u.bb_ultima.tipo] || u.bb_ultima.tipo} em ${fmtDia(u.bb_ultima.quando)} (${u.bb_ultima.repo || ''})` : '', Acao: TIPO[bbProd(u)?.acao?.tipo] || '', Repositorio: bbProd(u)?.acao?.repo || '',
    [`Atividade ${dias} dias`]: resumoBB(bbProd(u)?.contagem), 'Na Atlassian': u.fora_da_org ? 'fora da org' : u.ativo ? 'ativo' : 'suspenso',
    Papel: u.bb_papel === 'collaborator' ? 'Colaborador (so repositorio)' : u.bb_papel === 'owner' ? 'Admin' : u.bb_papel ? 'Membro' : '',
    Permissoes: Array.isArray(u.bb_acesso) ? u.bb_acesso.length : '',
    Excecao: u.excecao_bb ? `ate ${fmtData(u.excecao_bb.ate)}: ${u.excecao_bb.motivo || ''}` : '',
  })), visao === 'atl' ? 'atlassian-jira-confluence.csv' : 'bitbucket-membros.csv');

  if (st && !st.configurado) {
    return <Notice tone="warning">Atlassian não configurado: faltam <strong>ATLASSIAN_ORG_ID</strong> e <strong>ATLASSIAN_API_KEY</strong> no .env do servidor.</Notice>;
  }

  const Card = ({ titulo, valor, nota, cor, onClick, icon }) => (
    <div className="card" style={{ padding: 16, borderTop: cor ? `3px solid ${cor}` : undefined, cursor: onClick ? 'pointer' : undefined }}
      onClick={onClick} role={onClick ? 'button' : undefined} tabIndex={onClick ? 0 : undefined}
      onKeyDown={onClick ? (e => { if (e.key === 'Enter') onClick(); }) : undefined}>
      <div className="small muted row" style={{ gap: 6 }}>{icon}{titulo}</div>
      <div style={{ fontSize: 28, fontWeight: 700, color: cor }}>{valor}</div>
      <div className="xs muted">{nota}</div>
    </div>
  );

  const excecaoUI = (u, exc, ignoradoFixo, candidato) => (
    <>
      {exc?.motivo && <div className="xs muted">{exc.motivo}</div>}
      {manter === u.account_id ? (
        <div className="row" style={{ gap: 6, marginTop: 6, flexWrap: 'wrap' }}>
          <select className="input" value={prazo} onChange={e => setPrazo(e.target.value)} aria-label="Prazo da exceção" style={{ height: 28 }}>
            <option value={30}>30 dias</option><option value={90}>90 dias</option><option value={180}>180 dias</option><option value={365}>1 ano</option>
          </select>
          <input className="input" placeholder={visao === 'atl' ? 'Motivo (ex.: usa o Jira só no fechamento)' : 'Motivo (ex.: dev ativo)'} value={motivo}
            onChange={e => setMotivo(e.target.value)} style={{ height: 28, minWidth: 200 }} aria-label="Motivo" />
          <button type="button" className="btn btn--primary btn--sm" onClick={() => salvarExcecao(u)}>Salvar</button>
          <button type="button" className="btn btn--ghost btn--sm" onClick={() => setManter(null)}>Cancelar</button>
        </div>
      ) : exc ? (
        <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 4 }} onClick={() => removerExcecao(u)}>Remover exceção</button>
      ) : !ignoradoFixo && candidato ? (
        <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 4 }} onClick={() => { setManter(u.account_id); setMotivo(''); setPrazo(90); }}>Manter (exceção com prazo)</button>
      ) : null}
    </>
  );

  return (
    <div className="stack" style={{ gap: 16 }}>
      <div className="row" style={{ justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 className="h1" style={{ margin: 0 }}>Atlassian</h1>
          <p className="muted small" style={{ margin: '4px 0 0' }}>Jira, Confluence, Jira Service Management e Bitbucket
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
            : <>{resultado.ok} acesso(s) suspenso(s) no Jira/Confluence (o Bitbucket não muda){resultado.errors ? `, ${resultado.errors} com erro` : ''}. Para desfazer: Desligamentos → Verificar → Histórico.</>}
          {resultado.results.filter(r => r.status === 'erro' || r.status === 'bloqueado').map(r => (
            <div key={r.account_id} className="xs">{r.name || r.email}: {r.detail}</div>
          ))}
        </Notice>
      )}
      {!st && !error && <Skeleton rows={4} height={60} />}

      {st && (
        <>
          <Segmented label="Visão" value={visao} onChange={trocarVisao} options={[
            { value: 'atl', label: 'Jira / Confluence', count: st.ativos },
            ...(bb.membros ? [{ value: 'bb', label: 'Bitbucket', count: bb.membros }] : []),
          ]} />

          {visao === 'atl' ? (
            <>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))', gap: 12 }}>
                <Card titulo="Com acesso ativo" valor={st.ativos} nota="pessoas cobradas hoje (licença sob demanda)" onClick={() => setSituacao('ativos')} />
                <Card titulo={`Sem uso há ${dias}+ dias`} valor={st.sem_uso} icon={<Clock size={14} />} cor={st.sem_uso ? 'var(--priority)' : undefined}
                  nota={`não usam nenhum produto da Atlassian${st.ignorados ? ` · ${st.ignorados} ignorada(s) pela regra` : ''}`} onClick={() => setSituacao('sem_uso')} />
                <Card titulo="Suspensas" valor={st.suspensos} nota="sem acesso e sem cobrança" onClick={() => setSituacao('suspensos')} />
              </div>

              <div className="card" style={{ padding: 0 }}>
                <div style={{ overflowX: 'auto' }}>
                  <table className="table">
                    <thead><tr><th>Produto</th><th style={{ textAlign: 'right' }}>Ativos</th><th style={{ textAlign: 'right' }}>Sem uso {dias}+ dias</th><th style={{ textAlign: 'right' }}>Suspensos</th></tr></thead>
                    <tbody>
                      {st.produtos.filter(p => p.key !== 'bitbucket').map(p => (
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
            </>
          ) : (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))', gap: 12 }}>
              <Card titulo="Para remover" valor={st.bb_remocao?.a_remover ?? 0} icon={<ListChecks size={14} />} cor={st.bb_remocao?.a_remover ? 'var(--danger)' : undefined}
                nota={`sem atividade ou desligados${st.bb_remocao?.aguardando ? ` · ${st.bb_remocao.aguardando} aguardando confirmação` : ''}`} onClick={() => setSituacao('remover')} />
              <Card titulo="Removidos" valor={st.bb_remocao?.confirmadas?.length ?? 0} icon={<History size={14} />}
                nota="histórico: última atividade e permissões que tinham" onClick={() => setSituacao('removidos')} />
              <Card titulo="Membros do workspace" valor={bb.membros} nota="com acesso aos repositórios" onClick={() => setSituacao('membros')} />
              <Card titulo={`Sem atividade há ${dias}+ dias`} valor={bb.uso_lido ? bb.sem_uso : '—'} icon={<Clock size={14} />} cor={bb.sem_uso ? 'var(--priority)' : undefined}
                nota={bb.uso_lido ? 'nenhum commit, PR, revisão ou aprovação' : 'uso ainda não lido'} onClick={() => setSituacao('sem_uso')} />
              <Card titulo="Desligados (RH)" valor={bb.suspensos_na_org} cor={bb.suspensos_na_org ? 'var(--danger)' : undefined}
                nota="na lista de desligados do RH e ainda com acesso aos repositórios" onClick={() => setSituacao('pendentes')} />
              <Card titulo="Fora da organização" valor={bb.fora_da_org} nota="contas só do Bitbucket (sem e-mail)" onClick={() => setSituacao('fora_da_org')} />
            </div>
          )}

          {situacao !== 'removidos' && (
          <div className="card" style={{ padding: 0 }}>
            <div className="row" style={{ padding: 12, gap: 8, flexWrap: 'wrap', borderBottom: '1px solid var(--line-soft)' }}>
              <div style={{ position: 'relative', flex: 1, minWidth: 220 }}>
                <Search size={14} style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--subtle)' }} />
                <input className="input" style={{ width: '100%', paddingLeft: 30 }} placeholder="Buscar nome ou e-mail" value={busca} onChange={e => setBusca(e.target.value)} aria-label="Buscar" />
              </div>
              <select className="input" value={situacao} onChange={e => setSituacao(e.target.value)} aria-label="Situação">
                {FILTROS[visao].map(([v, l]) => <option key={v} value={v}>{l}{v === 'sem_uso' ? ` há ${dias}+ dias` : ''}</option>)}
              </select>
              {visao === 'atl' && (
                <select className="input" value={produto} onChange={e => setProduto(e.target.value)} aria-label="Produto">
                  <option value="">Todos os produtos</option>
                  {(st.produtos || []).filter(p => p.key !== 'bitbucket').map(p => <option key={p.key} value={p.key}>{p.nome}</option>)}
                </select>
              )}
              <button type="button" className="btn btn--ghost btn--sm" onClick={exportar} disabled={!lista.length}><Download size={14} />CSV</button>
            </div>

            {visao === 'bb' && st.bitbucket_workspace && (remocaoGuiada || situacao === 'pendentes' || situacao === 'sem_uso') && lista.length > 0 && (
              <div className="row" style={{ padding: 12, gap: 12, flexWrap: 'wrap', justifyContent: 'space-between', background: 'var(--surface-2)', borderBottom: '1px solid var(--line-soft)' }}>
                <div className="small" style={{ flex: 1, minWidth: 260 }}>
                  {remocaoGuiada ? (
                    <ol style={{ margin: 0, paddingLeft: 18 }}>
                      <li>Abra o Bitbucket (botão ao lado) e procure a pessoa pelo nome (botão <em>Copiar</em> na linha).</li>
                      <li>Clique em <em>Remove</em>. Se a linha mostrar <strong>Colaborador</strong>, o acesso é direto no repositório e o <em>Remove</em> pode não tirar (às vezes a pessoa some do User directory e continua com acesso): remova em cada link da linha (User and group access).</li>
                      <li>Volte aqui, marque quem você removeu e clique em <em>Marcar como removidos</em>.</li>
                      <li>O próximo sync confirma: quem saiu vai para "Removidos confirmados"; quem continuar no workspace aparece com aviso.</li>
                    </ol>
                  ) : <>A API do Bitbucket não permite remover membros: use a <strong>Remoção guiada</strong> para não perder o controle de quem já saiu.</>}
                </div>
                <a className="btn btn--danger btn--sm" href={`https://bitbucket.org/${encodeURIComponent(st.bitbucket_workspace)}/workspace/settings/user-directory`}
                  target="_blank" rel="noopener noreferrer"><ExternalLink size={14} />Abrir Bitbucket</a>
              </div>
            )}

            {sel.size > 0 && (
              <div className="row" style={{ padding: 12, gap: 8, flexWrap: 'wrap', background: 'var(--surface-2)', borderBottom: '1px solid var(--line-soft)' }}>
                {visao === 'bb' ? (
                  <>
                    <span className="small"><strong>{sel.size}</strong> selecionada(s)</span>
                    <button type="button" className="btn btn--primary btn--sm" onClick={() => marcarRemovidos([...sel])}><CheckCircle2 size={14} />Marcar como removidos no Bitbucket</button>
                    <button type="button" className="btn btn--ghost btn--sm" onClick={() => setSel(new Set())}>Limpar</button>
                  </>
                ) : !confirmar ? (
                  <>
                    <span className="small"><strong>{sel.size}</strong> selecionada(s){sel.size >= MAX ? ` (máximo ${MAX} por vez)` : ''}</span>
                    <button type="button" className="btn btn--danger btn--sm" onClick={() => setConfirmar(true)}><PauseCircle size={14} />Suspender no Jira/Confluence</button>
                    <button type="button" className="btn btn--ghost btn--sm" onClick={() => setSel(new Set())}>Limpar</button>
                  </>
                ) : (
                  <>
                    <span className="small">
                      Suspender <strong>{escolhidos.length}</strong> pessoa(s) no Jira, Confluence e demais produtos da Atlassian?
                      Deixam de ser cobradas; o <strong>Bitbucket não muda</strong>. {!st.acoes_ligadas && <em>(modo real desligado: vai só simular)</em>}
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
              {visao === 'atl' ? (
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
                        <td>{u.name || '—'}<div className="mono xs muted">{u.email}</div></td>
                        <td>
                          {u.excecao_atl ? <Badge tone="info" title={u.excecao_atl.motivo || ''}>Exceção até {fmtData(u.excecao_atl.ate)}</Badge>
                            : u.ignorado ? <Badge title="Regra ATLASSIAN_IGNORAR: não entra em sem uso, alertas nem suspensão">Ignorado (regra)</Badge>
                            : !u.ativo ? <Badge>Suspenso</Badge>
                            : u.sem_uso ? <Badge tone="warning"><Clock size={12} />Sem uso {dias}+ dias</Badge>
                            : <Badge tone="success">Ativo</Badge>}
                          {excecaoUI(u, u.excecao_atl, u.ignorado, u.ativo && u.sem_uso)}
                        </td>
                        <td className="small">{atlProds(u).map(p => (
                          <div key={p.key} className={cx(p.sem_uso && u.ativo && 'muted')}>{p.nome} <span className="xs muted">· {quando(p.dias)}</span></div>
                        ))}</td>
                        <td className="small mono">{fmtDia(ultimo(atlProds(u)))}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <table className="table">
                  <thead><tr>
                    {remocaoGuiada && <th style={{ width: 32 }}>
                      <input type="checkbox" aria-label="Selecionar todos" checked={todosMarcados} onChange={marcarTodos} disabled={!selecionaveis.length} />
                    </th>}
                    <th>Pessoa</th><th>Situação</th><th>Última atividade</th><th>Atividade em {dias} dias</th><th>Na Atlassian</th>
                  </tr></thead>
                  <tbody>
                    {!users && <tr><td colSpan={6}><Skeleton rows={5} height={36} /></td></tr>}
                    {users && lista.length === 0 && <tr><td colSpan={6} className="small muted">{remocaoGuiada ? 'Ninguém para remover.' : 'Ninguém neste filtro.'}</td></tr>}
                    {lista.map(u => {
                      const p = bbProd(u);
                      return (
                        <tr key={u.account_id}>
                          {remocaoGuiada && <td>{!u.bb_remocao && (
                            <input type="checkbox" aria-label={`Selecionar ${u.name || emailDe(u)}`} checked={sel.has(u.account_id)} onChange={() => toggle(u.account_id)} />
                          )}</td>}
                          <td>{u.name || '—'}
                            {remocaoGuiada && u.name && (
                              <button type="button" className="btn btn--ghost btn--sm" style={{ marginLeft: 6, height: 22, padding: '0 6px' }} onClick={() => copiar(u, u.name)} title="Copiar o nome para buscar no Bitbucket">
                                {copiado === u.account_id ? <CheckCircle2 size={12} /> : <Copy size={12} />}{copiado === u.account_id ? 'Copiado' : 'Copiar'}
                              </button>
                            )}
                            <div className="mono xs muted">{u.email || (u.email_commit
                              ? <span title="O Bitbucket não informa o e-mail desta conta; este é o e-mail usado nos commits dela">{u.email_commit} · visto em commit</span>
                              : 'e-mail não informado pelo Bitbucket')}</div></td>
                          <td>
                            {u.bb_remocao ? <Badge tone={u.bb_remocao.ainda_aparece ? 'danger' : 'info'}
                                title={`Marcado em ${fmtDia(u.bb_remocao.marcado_em?.replace(' ', 'T') + 'Z')}${u.bb_remocao.marcado_por ? ` por ${u.bb_remocao.marcado_por}` : ''}`}>
                                {u.bb_remocao.ainda_aparece ? 'Removido, mas ainda aparece' : 'Removido · aguardando sync'}</Badge>
                              : u.excecao_bb ? <Badge tone="info" title={u.excecao_bb.motivo || ''}>Exceção até {fmtData(u.excecao_bb.ate)}</Badge>
                              : u.ignorado ? <Badge title="Regra ATLASSIAN_IGNORAR">Ignorado (regra)</Badge>
                              : u.bb_pendente ? <Badge tone="danger" title={u.rh ? `RH: ${u.rh.nome_rh || ''} · desligado em ${fmtData(u.rh.desligado_em)}${u.rh.confianca === 'revisar' ? ' · casamento a revisar' : ''}` : ''}>
                                  Desligado (RH){u.rh?.confianca === 'revisar' ? ' · revisar' : ''}</Badge>
                              : u.bb_sem_uso ? <Badge tone="warning"><Clock size={12} />Sem atividade {dias}+ dias</Badge>
                              : <Badge tone="success">Em uso</Badge>}
                            {u.bb_papel === 'collaborator' && (
                              <div style={{ marginTop: 4 }}><Badge tone="warning" title="Não é membro do workspace: o acesso vem de permissão dada direto no repositório">Colaborador · acesso só por repositório</Badge></div>
                            )}
                            {u.bb_papel === 'collaborator' && (u.bb_pendente || u.bb_sem_uso || u.bb_remocao) && Array.isArray(u.bb_acesso) && u.bb_acesso.length > 0 ? (
                              <div className="xs" style={{ marginTop: 4 }}>
                                <div style={{ color: 'var(--danger)' }}>Para tirar o acesso, remova em cada repositório:</div>
                                {u.bb_acesso.slice(0, 10).map(a => (
                                  <div key={a.full_name || a.repo}>
                                    {a.full_name ? <a href={`https://bitbucket.org/${a.full_name}/admin/permissions`} target="_blank" rel="noopener noreferrer" className="mono">
                                      <ExternalLink size={11} /> {a.repo}</a> : <span className="mono">{a.repo}</span>} <span className="muted">({a.permissao})</span>
                                  </div>
                                ))}
                                {u.bb_acesso.length > 10 && <div className="muted">+{u.bb_acesso.length - 10} repositório(s)</div>}
                              </div>
                            ) : (u.bb_pendente || u.bb_sem_uso || u.bb_remocao) && Array.isArray(u.bb_acesso) && u.bb_acesso.length > 0 && (
                              <div className="xs muted" style={{ marginTop: 4 }} title={u.bb_acesso.map(a => `${a.repo} (${a.permissao})`).join('\n')}>
                                acesso a {u.bb_acesso.length} repositório(s)
                              </div>
                            )}
                            {u.bb_remocao?.ainda_aparece && (
                              <div className="xs" style={{ color: 'var(--danger)', marginTop: 4 }}>{u.bb_papel === 'collaborator'
                                ? 'saiu do workspace, mas ainda tem acesso direto nos repositórios acima'
                                : 'o último sync ainda viu a pessoa como membro: confira se a remoção foi salva e remova de novo'}</div>
                            )}
                            {u.bb_remocao ? <button type="button" className="btn btn--ghost btn--sm" style={{ marginTop: 4 }} onClick={() => desmarcar(u)}>Desfazer marcação</button>
                              : excecaoUI(u, u.excecao_bb, u.ignorado, u.bb_pendente || u.bb_sem_uso)}
                          </td>
                          <td className={cx('small', p && !p.sem_data && (p.dias === null || p.dias === undefined) && 'muted')}>
                            {p?.acao ? <>{TIPO[p.acao.tipo] || p.acao.tipo} · {usoBB(p, dias)}<div className="xs muted mono">{p.acao.repo}</div></> : usoBB(p, dias)}
                            {!p?.acao && u.bb_ultima && (u.bb_ultima.quando ? (
                              <div className="xs" style={{ marginTop: 4, color: 'var(--text)' }} title="Última ação encontrada no Bitbucket, fora da janela de uso (só informação)">
                                Última vez: {TIPO[u.bb_ultima.tipo] || u.bb_ultima.tipo} {quando(u.bb_ultima.dias)} ({fmtDia(u.bb_ultima.quando)})
                                <div className="muted mono">{u.bb_ultima.repo}</div>
                              </div>
                            ) : <div className="xs muted" style={{ marginTop: 4 }}>nenhum commit ou PR encontrado no histórico recente dos repositórios</div>)}
                          </td>
                          <td className="small">{resumoBB(p?.contagem) || <span className="muted">—</span>}</td>
                          <td className="small">{u.fora_da_org ? <span className="muted">fora da organização</span>
                            : !u.ativo ? <span className="muted">suspenso</span>
                            : atlProds(u).length ? `ativo (${atlProds(u).map(x => x.nome).join(', ')})` : <span className="muted">sem produto</span>}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          </div>
          )}

          {visao === 'bb' && situacao === 'removidos' && !st.bb_remocao?.confirmadas?.length && (
            <div className="card small muted" style={{ padding: 16 }}>Ninguém removido ainda. Use a <strong>Remoção guiada</strong> e marque quem você tirou do Bitbucket.</div>
          )}
          {visao === 'bb' && (remocaoGuiada || situacao === 'removidos') && st.bb_remocao?.confirmadas?.length > 0 && (
            <div className="card" style={{ padding: 0 }}>
              <div className="row" style={{ padding: 12, borderBottom: '1px solid var(--line-soft)', justifyContent: 'space-between' }}>
                <div className="small"><strong>Removidos confirmados</strong> <span className="muted">· o sync não encontrou mais no workspace · histórico com a última atividade e as permissões que tinham</span></div>
                <div className="row" style={{ gap: 6 }}>
                  {situacao === 'removidos' && <button type="button" className="btn btn--ghost btn--sm" onClick={() => setSituacao('membros')}><ArrowLeft size={14} />Voltar aos membros</button>}
                  <button type="button" className="btn btn--ghost btn--sm" onClick={exportarHistorico}><Download size={14} />Exportar histórico</button>
                </div>
              </div>
              <div style={{ overflowX: 'auto' }}>
                <table className="table">
                  <thead><tr><th>Pessoa</th><th>Última atividade (justificativa)</th><th>Permissões que tinha</th><th>Marcado em</th><th>Confirmado em</th><th>Por</th></tr></thead>
                  <tbody>
                    {st.bb_remocao.confirmadas.map(r => (
                      <tr key={r.account_id}>
                        <td>{r.nome || '—'}<div className="mono xs muted">{r.email}</div></td>
                        <td className="small" style={{ maxWidth: 380 }}><Evidencia ev={r.evidencia} /></td>
                        <td className="small" style={{ maxWidth: 360 }}>{r.permissoes?.length ? (
                          <details>
                            <summary style={{ cursor: 'pointer' }}>{r.permissoes.length} repositório(s) · {resumoPerm(r.permissoes)}</summary>
                            <div className="xs mono" style={{ marginTop: 6, maxHeight: 220, overflowY: 'auto' }}>
                              {r.permissoes.map(a => <div key={a.full_name || a.repo}>{a.repo} <span className="muted">({PERM[a.permissao] || a.permissao})</span></div>)}
                            </div>
                            {r.permissoes_lidas_em && <div className="xs muted" style={{ marginTop: 4 }}>lidas em {fmtDia(r.permissoes_lidas_em.replace(' ', 'T') + 'Z')}</div>}
                          </details>
                        ) : <span className="xs muted">não registradas (removido antes do histórico)</span>}</td>
                        <td className="small mono">{fmtDia(r.marcado_em?.replace(' ', 'T') + 'Z')}</td>
                        <td className="small mono">{fmtDia(r.confirmado_em?.replace(' ', 'T') + 'Z')}</td>
                        <td className="small">{r.marcado_por || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
