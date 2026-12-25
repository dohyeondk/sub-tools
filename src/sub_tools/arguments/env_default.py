import argparse
import os


class EnvDefault(argparse.Action):
    """
    https://stackoverflow.com/a/10551190
    """

    def __init__(self, env_name, required=True, default=None, **kwargs):
        self.env_name = env_name
        self.env_var_empty = False
        if env_name and env_name in os.environ:
            value = os.environ[env_name]
            if value.strip():
                default = value
            else:
                self.env_var_empty = True
        if required and default:
            required = False
        super(EnvDefault, self).__init__(default=default, required=required, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
