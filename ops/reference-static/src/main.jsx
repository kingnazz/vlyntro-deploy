import { createRoot } from 'react-dom/client';

function App() {
  return <main><h1>Static reference</h1><p>Built on the Mac Studio, served read-only.</p><p>Release 2</p></main>;
}

createRoot(document.getElementById('root')).render(<App />);
