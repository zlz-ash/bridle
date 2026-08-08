import { useEffect, useRef, useState } from 'react';
import { ChevronIcon, PlusIcon, CheckIcon, FolderIcon } from './Icons';
import { pickWorkspaceDirectory } from '../lib/workspaceDirectoryPicker';
import { parseApiError } from '../api/client';

export interface WorkspaceEntry {
  id: string;
  name: string;
  path: string;
}

interface Props {
  workspaces: WorkspaceEntry[];
  activeId: string | null;
  onSwitch: (id: string) => void;
  onCreate: (ws: { name: string; path: string }) => void | Promise<void>;
}

/** Render project selection; workspace inputs exit through switch/create callbacks. */
export function WorkspaceSwitcher({ workspaces, activeId, onSwitch, onCreate }: Props) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<{ folderName: string; path: string } | null>(null);
  const [picking, setPicking] = useState(false);
  const [opening, setOpening] = useState(false);
  const [pickNotice, setPickNotice] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const cur = activeId === null ? undefined : workspaces.find((w) => w.id === activeId);

  useEffect(() => {
    const onDoc = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
        setPicked(null);
      }
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, []);

  /** Keep menu clicks local; event input exits without closing the popover. */
  const stopMenuEvent = (e: React.SyntheticEvent) => {
    e.stopPropagation();
  };

  /** Ask the backend to open the system directory picker and return its result. */
  const pickDirectory = async (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    if (picking) return;
    setPicking(true);
    setPickNotice(null);
    try {
      const selected = await pickWorkspaceDirectory();
      if (selected.status === 'picked') {
        setPicked({ folderName: selected.name, path: selected.path });
      }
    } catch (error) {
      setPickNotice(`Could not open the local folder picker. ${parseApiError(error).message}`);
    } finally {
      setPicking(false);
    }
  };

  /** Create a registered project; picked folder input exits after resetting the menu state. */
  const create = async () => {
    if (!picked || opening) return;
    setOpening(true);
    setPickNotice(null);
    try {
      await onCreate({ name: picked.folderName, path: picked.path });
      setPicked(null);
      setOpen(false);
    } catch (error) {
      setPickNotice(`Could not open the selected project. ${parseApiError(error).message}`);
    } finally {
      setOpening(false);
    }
  };

  return (
    <div className="ws-switch" ref={rootRef}>
      <button
        className={'ws-trigger' + (open ? ' open' : '')}
        onClick={() => setOpen((o) => !o)}
        title={cur ? 'Switch workspace' : 'Open project'}
      >
        <span className="ws-dot" />
        <span className="ws-path">{cur?.name ?? 'Open project'}</span>
        <span className="ws-chev"><ChevronIcon /></span>
      </button>

      {open && (
        <div
          className="ws-menu"
          onMouseDown={stopMenuEvent}
          onClick={stopMenuEvent}
        >
          <div className="ws-menu-label">workspaces</div>
          <div className="ws-list">
            {workspaces.map((w) => (
              <button
                key={w.id}
                type="button"
                className={'ws-item' + (w.id === activeId ? ' active' : '')}
                onClick={() => { onSwitch(w.id); setOpen(false); }}
              >
                <span className="ws-item-main">
                  <span className="ws-item-name">{w.name}</span>
                  <span className="ws-item-path">{w.path}</span>
                </span>
                {w.id === activeId && <span className="ws-check"><CheckIcon /></span>}
              </button>
            ))}
          </div>

          {!picked ? (
            <>
              {pickNotice && (
                <div className="ws-pick-notice" role="status">{pickNotice}</div>
              )}
              <button
              type="button"
              className="ws-new"
              disabled={picking}
              onMouseDown={stopMenuEvent}
              onClick={(e) => { void pickDirectory(e); }}
            >
              <PlusIcon /> {picking ? 'Opening folder picker...' : 'New workspace from local folder...'}
            </button>
            </>
          ) : (
            <div className="ws-create">
              {pickNotice && (
                <div className="ws-pick-notice" role="alert">{pickNotice}</div>
              )}
              <div className="ws-create-file"><FolderIcon /> {picked.path}</div>
              <div className="ws-create-name" aria-label="Selected project name">
                {picked.folderName}
              </div>
              <div className="ws-create-actions">
                <button type="button" className="ws-cancel" disabled={opening} onClick={() => setPicked(null)}>Cancel</button>
                <button type="button" className="ws-confirm" disabled={opening} onClick={() => { void create(); }}>
                  {opening ? 'Opening…' : 'Open project'}
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
