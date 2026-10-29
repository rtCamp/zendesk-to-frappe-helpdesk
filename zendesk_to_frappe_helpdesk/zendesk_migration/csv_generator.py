import csv
import os

from frappe.utils import get_site_path


class CSVGenerator:
    """Write rows to a CSV file, buffering them and appending in batches."""

    def __init__(
        self,
        columns: list[str],
        filename: str,
        output_dir: str | None = None,
        encoding: str = "utf-8",
        buffer_size: int = 500,
        delete_old_file: bool = False,
    ):
        """Set up the CSV file and write its header row if the file does not exist yet.

        Args:
            columns: Column names
            filename: Name of the CSV file. ".csv" is added when missing.
            output_dir: Directory to save the file in. Defaults to the site directory.
            encoding: File encoding
            buffer_size: Number of rows to buffer before writing
            delete_old_file: Delete an existing file of the same name first
        """
        self.columns = columns
        self.filename = filename
        self.output_dir = output_dir or get_site_path()
        self.encoding = encoding
        self.buffer_size = buffer_size
        self.buffer = []
        self.filepath = self._setup_csv_file(delete_old_file)

    def _setup_csv_file(self, delete_old_file) -> str:
        """Build the CSV file path, creating the directory and the header row when needed."""
        os.makedirs(self.output_dir, exist_ok=True)

        if not self.filename.endswith(".csv"):
            self.filename += ".csv"

        filepath = os.path.join(self.output_dir, self.filename)

        if delete_old_file:
            if os.path.exists(filepath):
                os.remove(filepath)
                print(f"Deleted old CSV file: {filepath}")

        if not os.path.exists(filepath):
            self._write(filepath, "w", [self.columns])

        return filepath

    def _write(self, filepath: str, mode: str, rows: list) -> None:
        """Write *rows* with minimal quoting, an empty cell for None and the platform's line separator."""
        with open(filepath, mode, newline="", encoding=self.encoding) as csv_file:
            csv.writer(csv_file, lineterminator=os.linesep).writerows(rows)

    def add_row(self, row: list):
        """Add a single row to the buffer, writing the buffer out when it is full."""
        if len(row) != len(self.columns):
            raise ValueError(f"Row length ({len(row)}) doesn't match columns length ({len(self.columns)})")

        self.buffer.append(row)

        if len(self.buffer) >= self.buffer_size:
            self._flush_buffer()

    def _flush_buffer(self):
        """Append the buffered rows to the CSV file and clear the buffer."""
        if not self.buffer:
            return

        self._write(self.filepath, "a", self.buffer)

        print(f"Flushed {len(self.buffer)} rows to {self.filepath}")

        self.buffer.clear()

    def force_flush(self):
        """Write out the buffered rows regardless of the buffer size."""
        if self.buffer:
            print(f"Force flushing {len(self.buffer)} remaining rows...")
            self._flush_buffer()
