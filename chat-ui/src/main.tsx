import React from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { initRuntime, signIn } from './api/runtime';
import './styles.css';

const container = document.getElementById('root');
if (!container) throw new Error('#root not found');
const root = createRoot(container);

function SignInError({ message }: { message: string }) {
  return (
    <div className="signin-error">
      <p>{message}</p>
      <button type="button" onClick={() => void signIn()}>
        もう一度ログインする
      </button>
    </div>
  );
}

initRuntime().then(
  (ready) => {
    if (!ready) return; // leaving for the sign-in page
    root.render(
      <React.StrictMode>
        <App />
      </React.StrictMode>,
    );
  },
  (e: unknown) => root.render(<SignInError message={(e as Error).message} />),
);
