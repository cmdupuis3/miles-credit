// A unified diff, as text, with added and removed lines coloured. The diff comes from the studio (it applied the edit
// to the file on HPC without writing it), so what's shown is exactly what a save or an approval writes.

export function DiffView({ diff }: { diff: string }) {
  return (
    <div class="code diff">
      <pre>{diff.split('\n').map((line, i) => (
        <span key={i} class={line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@') ? 'hdr' :
          line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : ''}>{line}{'\n'}</span>
      ))}</pre>
    </div>
  );
}
