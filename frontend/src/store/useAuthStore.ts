import { create } from "zustand";

// === 认证 slice ===
interface AuthState {
  authRequired: boolean;
  authenticated: boolean;
  authReady: boolean;
  authRole: string | null;
  setAuthRequired: (v: boolean) => void;
  setAuthenticated: (v: boolean) => void;
  setAuthReady: (v: boolean) => void;
  setAuthRole: (v: string | null) => void;
}

export const useAuthStore = create<AuthState>((set) => ({
  authRequired: false,
  authenticated: false,
  authReady: false,
  authRole: null,
  setAuthRequired: (v) => set({ authRequired: v }),
  setAuthenticated: (v) => set({ authenticated: v }),
  setAuthReady: (v) => set({ authReady: v }),
  setAuthRole: (v) => set({ authRole: v }),
}));
