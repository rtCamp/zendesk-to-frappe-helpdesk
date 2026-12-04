import csv
import logging
import os

from frappe.utils import get_site_path

logger = logging.getLogger("zendesk_to_frappe_helpdesk")


class CSVGenerator:
    """Write rows to a CSV file, buffering them and appending in batches."""

    def __init__(
        self,
        columns: list[str],
        filename: str,
        output_dir: str | None = None,
        buffer_size: int = 500,
        delete_old_file: bool = False,
    ):
        """Set up *filename* (".csv" is added when missing) in *output_dir*, the site folder by default, and write
        its header row if the file does not exist yet. *delete_old_file* starts it afresh."""
        self.columns = columns
        self.filename = filename
        self.output_dir = output_dir or get_site_path()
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
                logger.info("Deleted old CSV file: %s", filepath)

        if not os.path.exists(filepath):
            self._write(filepath, "w", [self.columns])

        return filepath

    def _write(self, filepath: str, mode: str, rows: list) -> None:
        """Write *rows* as UTF-8 with minimal quoting, an empty cell for None and the platform's line separator."""
        with open(filepath, mode, newline="", encoding="utf-8") as csv_file:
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
        logger.debug("Flushed %s rows to %s", len(self.buffer), self.filepath)
        self.buffer.clear()

    def force_flush(self):
        """Write out the buffered rows regardless of the buffer size."""
        self._flush_buffer()
