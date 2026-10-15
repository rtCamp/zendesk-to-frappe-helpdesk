import os

import pandas as pd
from frappe.utils import get_site_path


class CSVGenerator:
    """
    A class to generate CSV files from array data using pandas with buffering.
    """

    def __init__(
        self,
        columns: list[str],
        filename: str,
        output_dir: str | None = None,
        encoding: str = "utf-8",
        buffer_size: int = 500,
        delete_old_file: bool = False,
    ):
        """
        Initialize the CSV generator with column names and file details.

        Args:
            columns: List of column names
            filename: Name of the CSV file
            output_dir: Directory to save the file
            encoding: File encoding (default: utf-8)
            buffer_size: Number of rows to buffer before writing (default: 500)
        """
        self.columns = columns
        self.filename = filename
        self.output_dir = output_dir or get_site_path()
        self.encoding = encoding
        self.buffer_size = buffer_size
        self.buffer = []
        self.df = None
        self.filepath = self._setup_csv_file(delete_old_file)
        self._create_dataframe()

    def _create_dataframe(self):
        """Create pandas DataFrame from columns."""
        try:
            self.df = pd.DataFrame([], columns=self.columns)
        except ValueError as e:
            raise ValueError(f"Error creating DataFrame: {e}")

    def _setup_csv_file(self, delete_old_file) -> str:
        """Setup the CSV file path and create directory if needed."""
        os.makedirs(self.output_dir, exist_ok=True)

        if not self.filename.endswith(".csv"):
            self.filename += ".csv"

        filepath = os.path.join(self.output_dir, self.filename)

        if delete_old_file:
            if os.path.exists(filepath):
                os.remove(filepath)
                print(f"Deleted old CSV file: {filepath}")

        if not os.path.exists(filepath):
            header_df = pd.DataFrame([], columns=self.columns)
            header_df.to_csv(filepath, index=False, encoding=self.encoding)

        return filepath

    def add_row(self, row: list):
        """
        Add a single row to the buffer.
        """
        if len(row) != len(self.columns):
            raise ValueError(f"Row length ({len(row)}) doesn't match columns length ({len(self.columns)})")

        self.buffer.append(row)

        if len(self.buffer) >= self.buffer_size:
            self._flush_buffer()

    def add_rows(self, rows: list[list]):
        """
        Add multiple rows to the buffer.
        """
        for row in rows:
            self.add_row(row)

    def _flush_buffer(self):
        """Write buffered data to CSV file and clear buffer."""
        if not self.buffer:
            return

        buffer_df = pd.DataFrame(self.buffer, columns=self.columns)

        buffer_df.to_csv(self.filepath, mode="a", header=False, index=False, encoding=self.encoding)

        print(f"Flushed {len(self.buffer)} rows to {self.filepath}")

        self.buffer.clear()

    def force_flush(self):
        """
        Force flush the buffer regardless of size.
        Useful for ensuring all data is written when done.
        """
        if self.buffer:
            print(f"Force flushing {len(self.buffer)} remaining rows...")
            self._flush_buffer()

    def get_buffer_status(self) -> dict:
        """
        Get current buffer status.
        """
        return {
            "buffer_size": self.buffer_size,
            "current_buffer_count": len(self.buffer),
            "remaining_capacity": self.buffer_size - len(self.buffer),
            "buffer_full": len(self.buffer) >= self.buffer_size,
        }

    def append_to_csv(self, data: list[list]):
        """
        Append data to the buffer (maintains compatibility with existing code).
        """
        self.add_rows(data)

    def finalize(self):
        """
        Finalize the CSV by flushing any remaining buffered data.
        Call this when you're done adding data.
        """
        self.force_flush()
        print(f"CSV generation completed: {self.filepath}")

    def delete_csv(self):
        """
        Delete the generated CSV file.
        """
        if os.path.exists(self.filepath):
            os.remove(self.filepath)
            print(f"Deleted CSV file: {self.filepath}")
        else:
            print(f"CSV file not found: {self.filepath}")
