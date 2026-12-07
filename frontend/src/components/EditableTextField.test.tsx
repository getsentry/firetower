import {render, screen, waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {describe, expect, it, vi} from 'vitest';
import {z} from 'zod';

import {EditableTextField} from './EditableTextField';

describe('EditableTextField', () => {
  it('renders display value', async () => {
    render(<EditableTextField value="Test value" onSave={async () => {}} />);

    const display = await screen.findByText('Test value');
    expect(display).toBeInTheDocument();
  });

  it('renders long unbroken content in the display', async () => {
    const longToken = 'https://example.com/' + 'a'.repeat(200);
    render(<EditableTextField value={longToken} onSave={async () => {}} />);

    const display = await screen.findByText(longToken);
    expect(display).toHaveTextContent(longToken);
  });

  it('renders long content in the labeled multiline display', async () => {
    const longToken = 'x'.repeat(300);
    render(
      <EditableTextField
        value={longToken}
        onSave={async () => {}}
        label="Description"
        multiline
      />
    );

    const display = await screen.findByText(longToken);
    expect(display).toHaveTextContent(longToken);
  });

  it('shows trigger button', async () => {
    render(<EditableTextField value="Test" onSave={async () => {}} />);

    const trigger = await screen.findByLabelText('Edit');
    expect(trigger).toBeInTheDocument();
  });

  it('enters edit mode when trigger is clicked', async () => {
    const user = userEvent.setup();

    render(<EditableTextField value="Test" onSave={async () => {}} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Test');
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue('Test');
  });

  it('calls onSave with new value when save button is clicked', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {});

    render(<EditableTextField value="Original" onSave={onSave} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Original');
    await user.clear(input);
    await user.type(input, 'Updated');

    const saveButton = await screen.findByText('Save');
    await user.click(saveButton);

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('Updated');
    });
  });

  it('cancels edit mode when cancel button is clicked', async () => {
    const user = userEvent.setup();

    render(<EditableTextField value="Original" onSave={async () => {}} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Original');
    await user.type(input, ' Changed');

    const cancelButton = await screen.findByText('Cancel');
    await user.click(cancelButton);

    await waitFor(() => {
      expect(screen.queryByDisplayValue('Original Changed')).not.toBeInTheDocument();
    });
  });

  it.each([
    {label: undefined, multiline: false, keys: '{Enter}'},
    {label: 'Title', multiline: false, keys: '{Enter}'},
    {label: 'Description', multiline: true, keys: '{Control>}{Enter}{/Control}'},
    {label: 'Description', multiline: true, keys: '{Meta>}{Enter}{/Meta}'},
  ])(
    'does not save when $keys is pressed on Cancel (label=$label, multiline=$multiline)',
    async ({label, multiline, keys}) => {
      const user = userEvent.setup();
      const onSave = vi.fn(async () => {});
      render(
        <EditableTextField
          value="Original"
          onSave={onSave}
          label={label}
          multiline={multiline}
        />
      );

      await user.click(screen.getByRole('button', {name: 'Edit'}));
      await user.type(screen.getByRole('textbox'), ' changed');
      await user.tab();
      await user.tab();
      expect(screen.getByRole('button', {name: 'Cancel'})).toHaveFocus();
      await user.keyboard(keys);

      expect(onSave).not.toHaveBeenCalled();
      if (!multiline) {
        expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
        expect(screen.getByText('Original')).toBeVisible();
      }
    }
  );

  it('preserves Enter activation of other buttons while editing', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {});
    const onClick = vi.fn();
    render(
      <>
        <EditableTextField value="Original" onSave={onSave} />
        <button type="button" onClick={onClick}>
          Other action
        </button>
      </>
    );

    await user.click(screen.getByRole('button', {name: 'Edit'}));
    await user.type(screen.getByRole('textbox'), ' changed');
    await user.tab();
    await user.tab();
    await user.tab();
    expect(screen.getByRole('button', {name: 'Other action'})).toHaveFocus();
    await user.keyboard('{Enter}');

    expect(onClick).toHaveBeenCalledOnce();
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByRole('textbox')).toHaveValue('Original changed');
  });

  it.each([
    {label: undefined, multiline: false, keys: '{Enter}'},
    {label: 'Title', multiline: false, keys: '{Enter}'},
    {label: 'Description', multiline: true, keys: '{Control>}{Enter}{/Control}'},
    {label: 'Description', multiline: true, keys: '{Meta>}{Enter}{/Meta}'},
  ])(
    'saves with $keys in the editor (label=$label, multiline=$multiline)',
    async ({label, multiline, keys}) => {
      const user = userEvent.setup();
      const onSave = vi.fn(async () => {});
      render(
        <EditableTextField
          value="Original"
          onSave={onSave}
          label={label}
          multiline={multiline}
        />
      );

      await user.click(screen.getByRole('button', {name: 'Edit'}));
      await user.type(screen.getByRole('textbox'), ' changed');
      if (multiline) {
        await user.keyboard('{Enter}Second line');
        expect(onSave).not.toHaveBeenCalled();
        expect(screen.getByRole('textbox')).toHaveValue('Original changed\nSecond line');
      }
      await user.keyboard(keys);

      expect(onSave).toHaveBeenCalledExactlyOnceWith(
        multiline ? 'Original changed\nSecond line' : 'Original changed'
      );
      expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    }
  );

  it('saves once when Enter activates the Save button', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {});
    render(<EditableTextField value="Original" onSave={onSave} />);

    await user.click(screen.getByRole('button', {name: 'Edit'}));
    await user.type(screen.getByRole('textbox'), ' changed');
    await user.tab();
    expect(screen.getByRole('button', {name: 'Save'})).toHaveFocus();
    await user.keyboard('{Enter}');

    expect(onSave).toHaveBeenCalledExactlyOnceWith('Original changed');
  });

  it('shows validation error when validation fails', async () => {
    const user = userEvent.setup();

    render(
      <EditableTextField
        value="Test"
        onSave={async () => {}}
        validationSchema={z.string().min(5, 'Must be at least 5 characters')}
      />
    );

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Test');
    await user.clear(input);
    await user.type(input, 'Hi');

    const saveButton = await screen.findByText('Save');
    await user.click(saveButton);

    const error = await screen.findByText('Must be at least 5 characters');
    expect(error).toBeInTheDocument();

    expect(input).toBeInTheDocument();
  });

  it('shows error message when save fails', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {
      throw new Error('Save failed');
    });

    render(<EditableTextField value="Test" onSave={onSave} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Test');
    await user.type(input, ' Updated');

    const saveButton = await screen.findByText('Save');
    await user.click(saveButton);

    await waitFor(() => {
      const error = screen.getByRole('alert');
      expect(error).toBeInTheDocument();
      expect(error).toHaveTextContent('Save failed');
    });

    expect(input).toBeInTheDocument();
  });

  it('supports multiline mode with textarea', async () => {
    const user = userEvent.setup();

    render(<EditableTextField value="Line 1" onSave={async () => {}} multiline={true} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const textarea = await screen.findByDisplayValue('Line 1');
    expect(textarea.tagName).toBe('TEXTAREA');
  });

  it('does not call onSave when value has not changed', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {});

    render(<EditableTextField value="Unchanged" onSave={onSave} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const saveButton = await screen.findByText('Save');
    await user.click(saveButton);

    expect(onSave).not.toHaveBeenCalled();

    await waitFor(() => {
      expect(screen.queryByDisplayValue('Unchanged')).not.toBeInTheDocument();
    });
  });

  it('shows saving state while save is in progress', async () => {
    const user = userEvent.setup();
    let resolveSave: () => void;
    const savePromise = new Promise<void>(resolve => {
      resolveSave = resolve;
    });
    const onSave = vi.fn(async () => savePromise);

    render(<EditableTextField value="Test" onSave={onSave} />);

    const trigger = await screen.findByLabelText('Edit');
    await user.click(trigger);

    const input = await screen.findByDisplayValue('Test');
    await user.type(input, ' Updated');

    const saveButton = await screen.findByText('Save');
    await user.click(saveButton);

    await waitFor(() => {
      expect(saveButton).toBeDisabled();
    });

    resolveSave!();

    await waitFor(() => {
      expect(screen.queryByDisplayValue('Test Updated')).not.toBeInTheDocument();
    });
  });

  it('renders with custom HTML element', async () => {
    render(<EditableTextField value="Heading" onSave={async () => {}} as="h2" />);

    const heading = await screen.findByText('Heading');
    expect(heading.tagName).toBe('H2');
  });
});
