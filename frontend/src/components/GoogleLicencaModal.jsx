import React, { useEffect, useMemo, useState } from 'react';
import { X, ArrowDownCircle, CheckCircle2, XCircle, ShieldCheck, Info, Download } from 'lucide-react';
import { api } from '../hooks/api.js';
import { exportCSV } from '../lib/csv.js';
import { useOffboarding } from '../hooks/useOffboarding.jsx';
import { Badge, Notice, Skeleton, cx, Spinner } from './ui.jsx';

// Contas Google JÁ suspensas que ainda seguram licença Enterprise: troca para Frontline Starter
// (mesma regra do desligamento pelo painel). Libera as vagas Enterprise sem deixar a conta sem
// licença. Simula ou aplica só o que foi marcado; cada troca pode ser desfeita no Histórico.
const RESULT = {
  simulado: ['Simulado', 'info', CheckCircle2], ok: ['Trocada', 'success', CheckCircle2],
  erro: ['Erro', 'danger', XCircle], bloqueado: ['Protegida', 'warning', ShieldCheck], ignorado: ['Ignorada', 'neutral', Info],
};

export default function GoogleLicencaModal({ onClose, onDone }) {
  const { config } = useOffboarding();
  const real = !!config?.enabled;
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [sel, setSel] = useState(new Set());
  const [tipo, setTipo] = useState('');
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState(null);
  const [typed, setTyped] = useState('');

  useEffect(() => {
    api.get('/google/licencas-suspensas', { noCache: true })
      .then(d => { setData(d); setSel(new Set(d.rows.filter(r => r.status === 'elegivel').slice(0, d.max_batch).map(r => r.email))); })
      .catch(e => setError(e.message || 'Não foi possível montar a lista.'));
  }, []);

  const tipos = useMemo(() => [...new Set((data?.rows || []).map(r => r.licenca))].sort(), [data]);
  const rows = (data?.rows || []).filter(r => !tipo || r.licenca === tipo);
  const visiveis = rows.filter(r => r.status === 'elegivel');
  const todosMarcados = visiveis.length > 0 && visiveis.every(r => sel.has(r.email));
  const escolhidos = (data?.rows || []).filter(r => r.status === 'elegivel' && sel.has(r.email));
  const max = data?.max_batch || 100;
  const canRun = !running && escolhidos.length > 0 && escolhidos.length <= max && (!real || typed.trim().toUpperCase() === 'APLICAR');

  const toggle = em => setSel(s => { const n = new Set(s); n.has(em) ? n.delete(em) : n.add(em); return n; });
  const toggleAll = () => setSel(s => { const n = new Set(s); visiveis.forEach(r => todosMarcados ? n.delete(r.email) : n.add(r.email)); return n; });

  const run = async () => {
    setRunning(true); setError(null);
    try { setResult(await api.post('/google/licencas-suspensas/aplicar', { mode: real ? 'aplicar' : 'simular', emails: escolhidos.map(r => r.email) })); }
    catch (e) { setError(e.message || 'Erro ao aplicar.'); }
    finally { setRunning(false); }
  };
  const close = result ? onDone : onClose;
  const exportar = () => exportCSV(rows.map(r => ({ Nome: r.name, Email: r.email, Unidade: r.org_unit || '/', Licenca: r.licenca,
    Situacao: r.status === 'elegivel' ? `Vai para ${data?.destino}` : r.detalhe })), 'google-suspensas-com-licenca.csv');
  const porTipo = Object.entries(data?.resumo?.por_tipo || {}).map(([k, v]) => `${v} ${k}`).join(', ');

  return (
    <div className="modal-backdrop" onClick={e => { if (e.target === e.currentTarget && !running) close(); }}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="glic-title" style={{ width: 'min(980px, 100%)' }}>
        <div className="modal__head">
          <div className="row"><ArrowDownCircle size={18} color="var(--priority)" />
            <h2 id="glic-title" className="h2">Contas suspensas com licença</h2></div>
          <button type="button" className="btn btn--ghost btn--sm" onClick={close} disabled={running} aria-label="Fechar"><X size={16} /></button>
        </div>
        <div className="modal__body">
          <div style={{ marginBottom: 12 }}>
            <Notice>Contas <strong>suspensas</strong> que ainda ocupam uma licença Enterprise passam para <strong>{data?.destino || 'Frontline Starter'}</strong>.
              A conta continua licenciada (e-mails e arquivos ficam guardados) e a vaga Enterprise fica livre para outra pessoa.
              {data && <> Já estão em {data.destino}: <strong>{data.resumo.ja_no_destino}</strong>. Vagas de {data.destino} sobrando: <strong>{data.vagas_destino ?? '?'}</strong>.</>}
              {' '}Dá para desfazer em Offboarding → Verificar → Histórico.</Notice>
          </div>
          {!real && <div style={{ marginBottom: 12 }}><Notice tone="warning">Modo <strong>simulação</strong>: nada será alterado no Google. Para valer, ligue o <strong>Modo real</strong> em Offboarding.</Notice></div>}
          {error && <div style={{ marginBottom: 12 }}><Notice tone="danger">{error}</Notice></div>}

          {!data && !error && <Skeleton rows={6} height={40} />}

          {data && !result && (
            <>
              <div className="row" style={{ justifyContent: 'space-between', marginBottom: 10, gap: 8, flexWrap: 'wrap' }}>
                <div className="row" style={{ gap: 8 }}>
                  <select className="input" style={{ height: 34 }} value={tipo} onChange={e => setTipo(e.target.value)} aria-label="Filtrar por licença">
                    <option value="">Todas as licenças</option>{tipos.map(t => <option key={t} value={t}>{t}</option>)}
                  </select>
                  <span className="small muted">{data.resumo.elegiveis} para trocar{porTipo ? ` (${porTipo})` : ''} · {data.resumo.protegidos} protegidas · {data.resumo.erros} para ver à mão</span>
                </div>
                <button type="button" className="btn btn--ghost btn--sm" onClick={exportar}><Download size={14} />CSV</button>
              </div>
              <div style={{ overflowX: 'auto' }}>
                <table className="table">
                  <thead><tr>
                    <th style={{ width: 36 }}><input type="checkbox" className="checkbox" checked={todosMarcados} onChange={toggleAll} aria-label="Marcar todas" disabled={!visiveis.length} /></th>
                    <th>Usuário</th><th>Unidade</th><th>Licença hoje</th><th>Situação</th>
                  </tr></thead>
                  <tbody>
                    {rows.length === 0 && <tr><td colSpan={5} className="small muted">Nenhuma conta suspensa segurando licença Enterprise.</td></tr>}
                    {rows.map(r => {
                      const ok = r.status === 'elegivel';
                      return (
                        <tr key={r.email} className={cx(ok && sel.has(r.email) && 'is-selected')} style={ok ? { cursor: 'pointer' } : { opacity: .6 }} onClick={() => ok && toggle(r.email)}>
                          <td><input type="checkbox" className="checkbox" checked={ok && sel.has(r.email)} disabled={!ok} onChange={() => toggle(r.email)} onClick={e => e.stopPropagation()} aria-label={`Marcar ${r.email}`} /></td>
                          <td>{r.name || '—'}<div className="mono xs muted">{r.email}</div></td>
                          <td className="small">{r.org_unit || '/'}</td>
                          <td className="small">{r.licenca}</td>
                          <td className="small">{ok ? <Badge tone="info"><Info size={12} />{data.destino}</Badge> : <><Badge tone={r.status === 'protegido' ? 'warning' : 'danger'}><ShieldCheck size={12} />{r.status === 'protegido' ? 'Protegida' : 'Ver à mão'}</Badge><div className="xs muted" style={{ marginTop: 3 }}>{r.detalhe}</div></>}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </>
          )}

          {result && (
            <table className="table">
              <thead><tr><th>Usuário</th><th>Resultado</th></tr></thead>
              <tbody>
                {result.results.map(r => {
                  const [label, tone, Icon] = RESULT[r.status] || [r.status];
                  return (
                    <tr key={r.email}>
                      <td>{r.name || '—'}<div className="mono xs muted">{r.email}</div></td>
                      <td className="small" style={{ maxWidth: 420 }}><Badge tone={tone}>{Icon && <Icon size={12} />}{label}</Badge><div className="xs muted" style={{ marginTop: 3 }}>{r.detail}</div></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
        <div className="modal__foot">
          {result ? (
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <span className="small">{result.real ? 'Concluído' : 'Simulação concluída'}: <strong>{result.real ? result.ok : result.results.filter(r => r.status === 'simulado').length} {result.real ? 'trocadas' : 'simuladas'}</strong>
                {result.errors ? `, ${result.errors} com erro` : ''}{result.ignorados ? `, ${result.ignorados} ignoradas` : ''}. Registrado em Verificar → Histórico.</span>
              <button type="button" className="btn btn--primary" onClick={onDone}>Fechar</button>
            </div>
          ) : (
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <span className="small muted">{data ? `${escolhidos.length} marcada(s)${escolhidos.length > max ? ` — máximo ${max} por vez` : ''}` : ''}</span>
              <div className="row">
                {real && escolhidos.length > 0 && (
                  <label className="row small">Digite <strong>APLICAR</strong>:
                    <input className="input" style={{ height: 34, width: 120 }} value={typed} onChange={e => setTyped(e.target.value)} aria-label="Digite APLICAR para confirmar" />
                  </label>
                )}
                <button type="button" className="btn" onClick={onClose} disabled={running}>Cancelar</button>
                <button type="button" className={cx('btn', real ? 'btn--priority' : 'btn--primary')} onClick={run} disabled={!canRun}>
                  {running && <Spinner size={14} />}{real ? `Trocar ${escolhidos.length}` : `Simular ${escolhidos.length}`}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
