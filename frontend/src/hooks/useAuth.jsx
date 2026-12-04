import React, { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { api } from './api.js';

// Sessão do painel. A API inteira exige login (o nginx confere a sessão); aqui só
// decidimos o que mostrar: tela de login ou o painel. Qualquer 401 volta para o login.
const AuthCtx = createContext(null);
export const APP_NOME = 'Painel de Licenças e Acessos';

export function AuthProvider({ children }) {
  const [user, setUser] = useState(undefined);   // undefined = verificando; null = deslogado

  useEffect(() => {
    api.get('/auth/me', { noCache: true }).then(d => setUser(d.usuario)).catch(() => setUser(null));
    const onExpired = () => { api.invalidate(); setUser(null); };
    window.addEventListener('painel:401', onExpired);
    return () => window.removeEventListener('painel:401', onExpired);
  }, []);

  const login = useCallback(async (usuario, senha) => {
    const d = await api.post('/auth/login', { usuario, senha });
    setUser(d.usuario);
  }, []);
  const logout = useCallback(async () => {
    try { await api.post('/auth/logout', {}); } catch { /* sai mesmo assim */ }
    api.invalidate(); setUser(null);
  }, []);
  const trocarSenha = useCallback(async (atual, nova) => {
    const d = await api.post('/auth/senha', { atual, nova });
    api.invalidate(); setUser(null);
    return d.message;
  }, []);

  return <AuthCtx.Provider value={{ user, login, logout, trocarSenha }}>{children}</AuthCtx.Provider>;
}

export const useAuth = () => useContext(AuthCtx);
