import React, { useState } from 'react';
import { X, UserX, CheckCircle2, RotateCcw, Link2Off, History } from 'lucide-react';
import { api } from '../hooks/api.js';
import { PLATFORM_LABELS as PL } from '../lib/platforms.js';
import { Notice, PlatformTag, Spinner, fmtDate } from './ui.jsx';

// "Pessoa errada": o painel casou uma conta com o desligado errado do RH (homônimo, nome comum...).
// Desfaz o casamento de vez; no Histórico, se a conta ainda estiver suspensa pelo painel, reativa junto.
const MOTIVOS = ['Outra pessoa com o mesmo nome', 'Continua trabalhando na empresa', 'Confirmado com o RH / unidade'];

export default function PessoaErradaModal({ item, onClose, onDone }) {
  const [motivo, setMotivo] = useState('');
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);
  const plat = PL[item.platform] || item.platform;

  const confirmar = async () => {
    setRunning(true); setError(null);
    try {
      const r = await api.post('/offboarding/pessoa-errada', {
        matricula: item.matricula, platform: item.platform, account_email: item.account_email, motivo, reativar: !!item.reativar,
      });
      setResult(r.message || 'Feito.');
    } catch (e) { setError(e.message || 'Erro ao desfazer o casamento.'); }
    finally { setRunning(false); }
  };
  const fechar = () => (result ? onDone() : onClose());

  const Passo = ({ icon: Icon, cor, children }) => (
    <li className="row small" style={{ gap: 10, alignItems: 'flex-start', flexWrap: 'nowrap', padding: '6px 0' }}>
      <Icon size={16} style={{ flexShrink: 0, marginTop: 2, color: cor }} /><span>{children}</span>
    </li>
  );

  return (
    <div className="modal-backdrop" onClick={e => { if (e.target === e.currentTarget && !running) fechar(); }}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="pe-title" style={{ maxWidth: 600 }}>
        <div className="modal__head">
          <div className="row"><UserX size={18} color="var(--priority)" /><h2 id="pe-title" className="h2">Pessoa errada?</h2></div>
          <button type="button" className="btn btn--ghost btn--sm" onClick={fechar} disabled={running} aria-label="Fechar"><X size={16} /></button>
        </div>

        <div className="modal__body">
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
            <div className="card" style={{ padding: 12 }}>
              <div className="xs muted" style={{ marginBottom: 6 }}>Conta encontrada</div>
              <div className="row" style={{ gap: 6 }}><PlatformTag platform={item.platform} /></div>
              <div className="mono small" style={{ marginTop: 6, wordBreak: 'break-all' }}>{item.account_email}</div>
            </div>
            <div className="card" style={{ padding: 12 }}>
              <div className="xs muted" style={{ marginBottom: 6 }}>Desligado no RH</div>
              <div className="small" style={{ fontWeight: 600 }}>{item.person_name}</div>
              <div className="xs muted mono" style={{ marginTop: 4 }}>
                {item.matricula}{item.termination_date ? ` · saiu ${fmtDate(item.termination_date)}` : ''}
              </div>
            </div>
          </div>

          {item.method && <div className="xs muted" style={{ marginTop: 10 }}>Como o painel ligou os dois: {item.method}</div>}

          {result ? (
            <div style={{ marginTop: 16 }}><Notice tone="success">{result}</Notice></div>
          ) : (
            <>
              <div className="small" style={{ fontWeight: 600, marginTop: 16 }}>O que vai acontecer</div>
              <ul style={{ listStyle: 'none', margin: '4px 0 0', padding: 0 }}>
                <Passo icon={Link2Off} cor="var(--priority)">O casamento é <strong>desfeito de vez</strong>: a conta sai da lista e não volta para esta pessoa.</Passo>
                {item.reativar
                  ? <Passo icon={RotateCcw} cor="var(--success)">A conta é <strong>reativada no {plat}</strong> (ainda está suspensa pelo painel).</Passo>
                  : <Passo icon={CheckCircle2} cor="var(--success)"><strong>Nada muda na conta</strong> no {plat}.</Passo>}
                <Passo icon={History} cor="var(--muted)">Fica registrado em Verificar → Histórico, com o motivo.</Passo>
              </ul>

              <label className="small" htmlFor="pe-motivo" style={{ display: 'block', fontWeight: 600, marginTop: 14 }}>Motivo <span className="muted" style={{ fontWeight: 400 }}>(opcional)</span></label>
              <div className="row" style={{ gap: 6, flexWrap: 'wrap', margin: '6px 0' }}>
                {MOTIVOS.map(m => (
                  <button key={m} type="button" className="btn btn--sm" onClick={() => setMotivo(m)}
                    style={motivo === m ? { borderColor: 'var(--accent)', color: 'var(--accent)' } : undefined}>{m}</button>
                ))}
              </div>
              <input id="pe-motivo" className="input" style={{ width: '100%' }} value={motivo} maxLength={300}
                onChange={e => setMotivo(e.target.value)} placeholder="Ex.: outro Thiago, operador de tráfego, continua na Piracicabana" />
            </>
          )}
        </div>

        <div className="modal__foot">
          {error && <div style={{ marginBottom: 10 }}><Notice tone="danger">{error}</Notice></div>}
          <div className="row" style={{ justifyContent: 'flex-end' }}>
            {result ? <button type="button" className="btn btn--primary" onClick={onDone}>Fechar</button> : (
              <>
                <button type="button" className="btn" onClick={onClose} disabled={running}>Cancelar</button>
                <button type="button" className="btn btn--primary" onClick={confirmar} disabled={running}>
                  {running ? <Spinner size={14} /> : <UserX size={14} />}{item.reativar ? 'Desfazer e reativar' : 'Desfazer casamento'}
                </button>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
